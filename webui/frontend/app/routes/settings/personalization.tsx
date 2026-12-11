import { App, Input, Radio } from 'antd'
import { useCallback, useEffect, useRef, useState } from 'react'
import {
  MemoryModelConfig,
  type MemoryModelValue
} from '~/components/project/MemoryModelConfig'
import { MsaSwitch } from '~/components/common/MsaSwitch'
import { MsaTextArea } from '~/components/common/MsaTextArea'
import { api, ApiError, orThrow } from '~/lib/api'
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
  const { modal } = App.useApp()
  const mounted = useRef(false)
  const confirmation = useRef<{ destroy: () => void } | null>(null)
  const instructionPending = useRef(false)
  const instructionConflicted = useRef(false)
  const instructionBlur = useRef(false)
  const [instructionSaving, setInstructionSaving] = useState(false)
  const initial = useLoaderData<typeof loader>()
  const settingsResource = useAgentSettings()
  const [content, setContent] = useState(initial.instruction.content)
  const instructionBaseline = useRef(initial.instruction.content)
  const profileBaseline = useRef(initial.profile)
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
  const profilePending = useRef({ agent_calls_user: false, description: false })
  const profileBlur = useRef({ agent_calls_user: false, description: false })
  const [profileSaving, setProfileSaving] = useState({ agent_calls_user: false, description: false })
  const profileRevision = useRef(0)
  const profileRead = useRef(0)

  const loadInstruction = useCallback(() => {
    const revision = instructionRevision.current
    const read = ++instructionRead.current
    void api.getInstruction('global', { fresh: true }).then((r) => {
      if (read === instructionRead.current && revision === instructionRevision.current
        && !instructionPending.current && !confirmation.current
        && instructionVersion.current === savedInstructionVersion.current) {
        instructionBaseline.current = r.content
        setContent(r.content)
      }
    }).catch(() => {})
  }, [])
  const loadProfile = useCallback(() => {
    const revision = profileRevision.current
    const read = ++profileRead.current
    void api.getProfile({ fresh: true }).then((next) => {
      if (read !== profileRead.current || revision !== profileRevision.current) return
      profileBaseline.current = next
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
    mounted.current = true
    loadInstruction()
    loadProfile()
    return () => {
      mounted.current = false
      confirmation.current?.destroy()
      confirmation.current = null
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
    if (!mounted.current || confirmation.current) return
    if (instructionPending.current) {
      instructionBlur.current = true
      return
    }
    if (!instructionConflicted.current && content === instructionBaseline.current) {
      savedInstructionVersion.current = instructionVersion.current
      return
    }
    const version = instructionVersion.current
    const accept = (next: { content: string }) => {
      if (!mounted.current) return
      instructionRevision.current++
      instructionBaseline.current = next.content
      instructionConflicted.current = false
      savedInstructionVersion.current = version
      if (version === instructionVersion.current) setContent(next.content)
    }
    instructionPending.current = true
    setInstructionSaving(true)
    instructionRevision.current++
    try {
      accept(await api.putInstruction('global', content, instructionBaseline.current, { silent: [409] }))
    } catch (error) {
      if (!(error instanceof ApiError) || error.status !== 409 || !mounted.current) return
      instructionConflicted.current = true
      const latest = await api.getInstruction('global', { fresh: true }).catch(() => null)
      if (!latest || !mounted.current || version !== instructionVersion.current) return
      confirmation.current = modal.confirm({
        title: t.widgets.documentConflictTitle,
        content: t.widgets.documentConflictHint,
        okText: t.resources.jsonOverwrite,
        cancelText: t.widgets.cancel,
        onOk: async () => {
          if (!mounted.current || version !== instructionVersion.current) return
          accept(await api.putInstruction('global', content, latest.content))
        },
        afterClose: () => { confirmation.current = null }
      })
    } finally {
      instructionPending.current = false
      if (mounted.current) setInstructionSaving(false)
    }
  }

  useEffect(() => {
    if (instructionSaving || !instructionBlur.current) return
    instructionBlur.current = false
    void saveInstruction()
  }, [instructionSaving, content])

  const saveProfile = async (patch: Partial<Pick<Profile, 'agent_calls_user' | 'description'>>) => {
    if (!mounted.current) return
    const changed: typeof patch = {}
    for (const field of ['agent_calls_user', 'description'] as const) {
      if (patch[field] === undefined) continue
      if (profilePending.current[field]) {
        // Only a real blur may replay this field after its accepted write.
        profileBlur.current[field] = true
      } else if (patch[field] !== profileBaseline.current?.[field]) {
        changed[field] = patch[field]
      } else {
        savedProfileVersions.current[field] = profileVersions.current[field]
      }
    }
    if (!Object.keys(changed).length) return
    const versions = { ...profileVersions.current }
    for (const field of ['agent_calls_user', 'description'] as const) {
      if (changed[field] !== undefined) profilePending.current[field] = true
    }
    setProfileSaving({ ...profilePending.current })
    profileRevision.current++
    const write = api.putProfile(changed)
    try {
      const next = await write
      if (!mounted.current) return
      profileRevision.current++
      profileBaseline.current = next
      for (const field of ['agent_calls_user', 'description'] as const) {
        if (changed[field] !== undefined) savedProfileVersions.current[field] = versions[field]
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
    } catch {} finally {
      for (const field of ['agent_calls_user', 'description'] as const) {
        if (changed[field] !== undefined) profilePending.current[field] = false
      }
      if (mounted.current) setProfileSaving({ ...profilePending.current })
    }
  }

  useEffect(() => {
    if (!profile) return
    for (const field of ['agent_calls_user', 'description'] as const) {
      if (profileSaving[field] || !profileBlur.current[field]) continue
      profileBlur.current[field] = false
      void saveProfile({ [field]: profile[field] })
    }
  }, [profileSaving, profile])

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
            if (!instructionPending.current && !instructionConflicted.current && !confirmation.current
              && e.target.value === instructionBaseline.current) {
              savedInstructionVersion.current = instructionVersion.current
            }
            setContent(e.target.value)
          }}
          onFocus={() => { instructionBlur.current = false }}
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
                if (!profilePending.current.agent_calls_user && value === profileBaseline.current?.agent_calls_user) savedProfileVersions.current.agent_calls_user = profileVersions.current.agent_calls_user
                setProfile((current) => current ? { ...current, agent_calls_user: value } : current)
              }}
              onFocus={() => { profileBlur.current.agent_calls_user = false }}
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
                if (!profilePending.current.description && value === profileBaseline.current?.description) savedProfileVersions.current.description = profileVersions.current.description
                setProfile((current) => current ? { ...current, description: value } : current)
              }}
              onFocus={() => { profileBlur.current.description = false }}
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
