import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { App } from 'antd'
import { api, ApiError } from '~/lib/api'
import { useOnProjectSettingsChanged } from '~/lib/events'
import { useT } from '~/lib/i18n'
import type { Scope } from '~/lib/types'
import { MsaTextArea } from '~/components/common/MsaTextArea'
import { WidgetCard } from './WidgetCard'
import InstructionIcon from '~/assets/icons/custom-instruction.svg?react'

export function InstructionsCard({ scope }: { scope: Scope }) {
  const { t } = useT()
  const { modal } = App.useApp()
  const [saving, setSaving] = useState(false)
  const pendingWrite = useRef(false)
  const conflicted = useRef(false)
  const confirmation = useRef<{ destroy: () => void } | null>(null)
  const [content, setContent] = useState('')
  const [loaded, setLoaded] = useState(false)
  const requestRevision = useRef(0)
  const draftRevision = useRef(0)
  const savedDraftRevision = useRef(0)
  const savedContent = useRef('')
  const baselineKnown = useRef(false)
  const pendingBlur = useRef(false)
  const activeScope = useRef<Scope | null>(null)
  const scopeRevision = useRef(0)
  const [editorLifetime, setEditorLifetime] = useState(0)

  const load = useCallback(() => {
    if (activeScope.current !== scope) return
    const revision = ++requestRevision.current
    const draftAtLoad = draftRevision.current
    const preserveDraft = pendingWrite.current || !!confirmation.current || draftAtLoad !== savedDraftRevision.current
    api.getInstruction(scope, { fresh: true }).then((r) => {
      if (requestRevision.current !== revision) return
      if (!baselineKnown.current) {
        savedContent.current = r.content
        baselineKnown.current = true
      }
      // Keep the original baseline while a draft is dirty.
      if (!preserveDraft && draftRevision.current === draftAtLoad) {
        savedContent.current = r.content
        setContent(r.content)
        savedDraftRevision.current = draftAtLoad
      }
      setLoaded(true)
    }).catch(() => {
      // The API already displays load errors through the global toast.
    })
  }, [scope])

  useLayoutEffect(() => {
    activeScope.current = scope
    setEditorLifetime(scopeRevision.current)
    setLoaded(false)
    setContent('')
    draftRevision.current = 0
    savedDraftRevision.current = 0
    savedContent.current = ''
    baselineKnown.current = false
    pendingBlur.current = false
    pendingWrite.current = false
    conflicted.current = false
    setSaving(false)
    load()
    return () => {
      activeScope.current = null
      confirmation.current?.destroy()
      confirmation.current = null
      scopeRevision.current++
      requestRevision.current++
    }
  }, [load, scope])
  // Re-fetch when the edit modal saves (it writes to the same endpoint).
  useOnProjectSettingsChanged(load, ['instructions'], scope)

  const onBlur = useCallback(async () => {
    if (activeScope.current !== scope || scopeRevision.current !== editorLifetime) return
    if (!loaded) {
      pendingBlur.current = true
      return
    }
    if (confirmation.current) return
    if (pendingWrite.current) {
      pendingBlur.current = true
      return
    }
    if (!conflicted.current && content === savedContent.current) {
      savedDraftRevision.current = draftRevision.current
      return
    }
    const scopeAtSave = scopeRevision.current
    const draftAtSave = draftRevision.current
    const isCurrent = () => activeScope.current === scope && scopeRevision.current === scopeAtSave
    const accept = (saved: { content: string }) => {
      if (!isCurrent()) return
      requestRevision.current++
      savedContent.current = saved.content
      conflicted.current = false
      savedDraftRevision.current = draftAtSave
      if (draftRevision.current === draftAtSave) setContent(saved.content)
    }
    pendingWrite.current = true
    setSaving(true)
    requestRevision.current++
    try {
      accept(await api.putInstruction(scope, content, savedContent.current, { silent: [409] }))
    } catch (error) {
      if (!(error instanceof ApiError) || error.status !== 409 || !isCurrent()) return
      conflicted.current = true
      const latest = await api.getInstruction(scope, { fresh: true }).catch(() => null)
      if (!latest || !isCurrent() || draftRevision.current !== draftAtSave) return
      confirmation.current = modal.confirm({
        title: t.widgets.documentConflictTitle,
        content: t.widgets.documentConflictHint,
        okText: t.resources.jsonOverwrite,
        cancelText: t.widgets.cancel,
        onOk: async () => {
          if (!isCurrent() || draftRevision.current !== draftAtSave) return
          accept(await api.putInstruction(scope, content, latest.content))
        },
        afterClose: () => { confirmation.current = null }
      })
    } finally {
      if (isCurrent()) {
        pendingWrite.current = false
        setSaving(false)
      }
    }
  }, [loaded, content, scope, modal, t, editorLifetime])

  // Replay only an actual blur, not subsequent focused typing.
  useEffect(() => {
    if (!loaded || saving || !pendingBlur.current) return
    pendingBlur.current = false
    void onBlur().catch(() => {})
  }, [loaded, saving, onBlur])

  return (
    <WidgetCard
      title={t.widgets.instructionsTitle}
      icon={<InstructionIcon className="h-5 w-5" />}
    >
      <MsaTextArea
        value={content}
        onChange={(e) => {
          if (activeScope.current !== scope || scopeRevision.current !== editorLifetime) return
          draftRevision.current++
          if (!pendingWrite.current && !conflicted.current && !confirmation.current && e.target.value === savedContent.current) {
            savedDraftRevision.current = draftRevision.current
          }
          setContent(e.target.value)
        }}
        onFocus={() => {
          if (activeScope.current === scope && scopeRevision.current === editorLifetime) pendingBlur.current = false
        }}
        onBlur={onBlur}
        autoSize={{ minRows: 10, maxRows: 10 }}
        placeholder={t.widgets.instructionsPlaceholder}
      />
    </WidgetCard>
  )
}
