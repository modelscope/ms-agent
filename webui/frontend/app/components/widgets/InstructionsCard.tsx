import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { api } from '~/lib/api'
import { useOnProjectSettingsChanged } from '~/lib/events'
import { useT } from '~/lib/i18n'
import type { Scope } from '~/lib/types'
import { MsaTextArea } from '~/components/common/MsaTextArea'
import { WidgetCard } from './WidgetCard'
import InstructionIcon from '~/assets/icons/custom-instruction.svg?react'

export function InstructionsCard({ scope }: { scope: Scope }) {
  const { t } = useT()
  const [content, setContent] = useState('')
  const [loaded, setLoaded] = useState(false)
  const requestRevision = useRef(0)
  const draftRevision = useRef(0)
  const savedDraftRevision = useRef(0)
  const savedContent = useRef('')
  const pendingBlur = useRef(false)
  const activeScope = useRef<Scope | null>(null)
  const scopeRevision = useRef(0)

  const load = useCallback(() => {
    if (activeScope.current !== scope) return
    const revision = ++requestRevision.current
    const draftAtLoad = draftRevision.current
    const preserveDraft = draftAtLoad !== savedDraftRevision.current
    api.getInstruction(scope, { fresh: true }).then((r) => {
      if (requestRevision.current !== revision) return
      savedContent.current = r.content
      // Draft edits must not discard a successful load or be replaced by it.
      if (!preserveDraft && draftRevision.current === draftAtLoad) {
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
    setLoaded(false)
    setContent('')
    draftRevision.current = 0
    savedDraftRevision.current = 0
    savedContent.current = ''
    pendingBlur.current = false
    load()
    return () => {
      activeScope.current = null
      scopeRevision.current++
      requestRevision.current++
    }
  }, [load, scope])
  // Re-fetch when the edit modal saves (it writes to the same endpoint).
  useOnProjectSettingsChanged(load, ['instructions'], scope)

  const onBlur = useCallback(async () => {
    if (activeScope.current !== scope) return
    if (!loaded) {
      pendingBlur.current = true
      return
    }
    const scopeAtSave = scopeRevision.current
    const draftAtSave = draftRevision.current
    requestRevision.current++
    try {
      // Enqueue immediately, before another component can enqueue its write.
      const saved = await api.putInstruction(scope, content)
      if (activeScope.current !== scope || scopeRevision.current !== scopeAtSave) return
      requestRevision.current++
      savedContent.current = saved.content
      savedDraftRevision.current = draftAtSave
    } catch {
      // The API reports failures; keep the draft dirty for a subsequent save.
    }
  }, [loaded, content, scope])

  // Replay only a blur that happened before loading, not subsequent typing.
  useEffect(() => {
    if (!loaded || !pendingBlur.current) return
    pendingBlur.current = false
    void onBlur().catch(() => {})
  }, [loaded, onBlur])

  return (
    <WidgetCard
      title={t.widgets.instructionsTitle}
      icon={<InstructionIcon className="h-5 w-5" />}
    >
      <MsaTextArea
        value={content}
        onChange={(e) => {
          draftRevision.current++
          setContent(e.target.value)
        }}
        onFocus={() => { pendingBlur.current = false }}
        onBlur={onBlur}
        autoSize={{ minRows: 10, maxRows: 10 }}
        placeholder={t.widgets.instructionsPlaceholder}
      />
    </WidgetCard>
  )
}
