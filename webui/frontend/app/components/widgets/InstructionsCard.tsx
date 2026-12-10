import { useCallback, useEffect, useRef, useState } from 'react'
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

  const load = useCallback(() => {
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

  useEffect(() => {
    setLoaded(false)
    setContent('')
    draftRevision.current = 0
    savedDraftRevision.current = 0
    savedContent.current = ''
    pendingBlur.current = false
    load()
    return () => { requestRevision.current++ }
  }, [load])
  // Re-fetch when the edit modal saves (it writes to the same endpoint).
  useOnProjectSettingsChanged(load, ['instructions'], scope)

  const onBlur = useCallback(async () => {
    if (!loaded) {
      pendingBlur.current = true
      return
    }
    if (content === savedContent.current) {
      savedDraftRevision.current = draftRevision.current
      return
    }
    const revision = ++requestRevision.current
    const draftAtSave = draftRevision.current
    const saved = await api.putInstruction(scope, content)
    if (requestRevision.current === revision) {
      savedContent.current = saved.content
      savedDraftRevision.current = draftAtSave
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
