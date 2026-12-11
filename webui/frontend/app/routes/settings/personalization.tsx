import { Input, Radio } from 'antd'
import { useCallback, useEffect, useRef, useState } from 'react'
import {
  MemoryModelConfig,
  type MemoryModelValue
} from '~/components/project/MemoryModelConfig'
import { MsaSwitch } from '~/components/common/MsaSwitch'
import { MsaTextArea } from '~/components/common/MsaTextArea'
import { api, orThrow } from '~/lib/api'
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

export default function PersonalizationSettings() {
  const { t } = useT()
  const initial = useLoaderData<typeof loader>()
  const settingsResource = useAgentSettings()
  const [content, setContent] = useState(initial.instruction.content)
  const [profile, setProfile] = useState<Profile | null>(initial.profile)
  const [settings, setSettings] = useState<AgentSettings | null>(settingsResource.items)
  const settingsVersion = useRef(0)
  const pendingWrites = useRef(0)
  const instructionVersion = useRef(0)
  const savedInstructionVersion = useRef(0)
  const instructionRevision = useRef(0)
  const instructionRead = useRef(0)
  const profileVersions = useRef({ agent_calls_user: 0, description: 0 })
  const savedProfileVersions = useRef({ agent_calls_user: 0, description: 0 })
  const profileRevision = useRef(0)
  const profileRead = useRef(0)

  const loadInstruction = useCallback(() => {
    const revision = instructionRevision.current
    const read = ++instructionRead.current
    void api.getInstruction('global', { fresh: true }).then((r) => {
      if (read === instructionRead.current && revision === instructionRevision.current
        && instructionVersion.current === savedInstructionVersion.current) setContent(r.content)
    }).catch(() => {})
  }, [])
  const loadProfile = useCallback(() => {
    const revision = profileRevision.current
    const read = ++profileRead.current
    void api.getProfile({ fresh: true }).then((next) => {
      if (read !== profileRead.current || revision !== profileRevision.current) return
      setProfile((current) => {
        const merged = { ...next }
        for (const field of ['agent_calls_user', 'description'] as const) {
          if (current && profileVersions.current[field] !== savedProfileVersions.current[field]) {
            merged[field] = current[field]
          }
        }
        return merged
      })
    }).catch(() => {})
  }, [])
  useEffect(() => {
    loadInstruction()
    loadProfile()
    return () => {
      instructionRead.current++
      profileRead.current++
    }
  }, [loadInstruction, loadProfile])
  useOnProjectSettingsChanged(loadInstruction, ['instructions'], 'global')
  useOnProjectSettingsChanged(loadProfile, ['profile'], 'global')
  useEffect(() => {
    if (!pendingWrites.current && settingsResource.items) setSettings(settingsResource.items)
  }, [settingsResource.items])

  const saveInstruction = async () => {
    const version = instructionVersion.current
    instructionRevision.current++
    const write = api.putInstruction('global', content)
    try {
      const next = await write
      instructionRevision.current++
      savedInstructionVersion.current = version
      if (version === instructionVersion.current) setContent(next.content)
    } catch {}
  }

  const saveProfile = async (patch: Partial<Pick<Profile, 'agent_calls_user' | 'description'>>) => {
    const versions = { ...profileVersions.current }
    profileRevision.current++
    const write = api.putProfile(patch)
    try {
      const next = await write
      profileRevision.current++
      for (const field of ['agent_calls_user', 'description'] as const) {
        if (patch[field] !== undefined) savedProfileVersions.current[field] = versions[field]
      }
      setProfile((current) => {
        const merged = { ...next }
        for (const field of ['agent_calls_user', 'description'] as const) {
          if (current && profileVersions.current[field] !== savedProfileVersions.current[field]) {
            merged[field] = current[field]
          }
        }
        return merged
      })
    } catch {}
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
      if (version === settingsVersion.current) setSettings(next)
    } catch {
      // API errors surface via the global toast (see root ApiErrorBridge).
      if (version === settingsVersion.current) {
        const next = await api.getAgentSettings({ fresh: true })
        if (version === settingsVersion.current) setSettings(next)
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
            instructionVersion.current++
            setContent(e.target.value)
          }}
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
                profileVersions.current.agent_calls_user++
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
                profileVersions.current.description++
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
              classNames={{ icon: 'mt-0.5 self-start!', label: 'min-w-0 flex-1' }}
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
          <div>
            <div className="flex items-center gap-3">
              <span className="text-sm text-msa-text-2">
                {t.personalization.memoryDefaultLabel}
              </span>
              <MsaSwitch
                checked={settings?.default_memory_enabled}
                onChange={(v) => updateSettings({ default_memory_enabled: v })}
              />
            </div>
            <div className="mt-1.5 text-xs text-msa-text-3">
              {t.personalization.memoryDefaultDesc}
            </div>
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
    </div>
  )
}
