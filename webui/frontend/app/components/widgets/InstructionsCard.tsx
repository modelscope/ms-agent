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
  const savedContent = useRef('')

  const load = useCallback(() => {
    const revision = ++requestRevision.current
    api.getInstruction(scope, { fresh: true }).then((r) => {
      if (requestRevision.current !== revision) return
      savedContent.current = r.content
      setContent(r.content)
      setLoaded(true)
    }).catch(() => {
      // The API already displays load errors through the global toast.
    })
  }, [scope])

  useEffect(() => {
    setLoaded(false)
    load()
    return () => { requestRevision.current++ }
  }, [load])
  // Re-fetch when the edit modal saves (it writes to the same endpoint).
  useOnProjectSettingsChanged(load, ['instructions'], scope)

  const onBlur = async () => {
    if (!loaded || content === savedContent.current) return
    const revision = ++requestRevision.current
    const saved = await api.putInstruction(scope, content)
    if (requestRevision.current === revision) savedContent.current = saved.content
  }

  return (
    <WidgetCard
      title={t.widgets.instructionsTitle}
      icon={<InstructionIcon className="h-5 w-5" />}
    >
      <MsaTextArea
        value={content}
        onChange={(e) => {
          requestRevision.current++
          setContent(e.target.value)
        }}
        onBlur={onBlur}
        autoSize={{ minRows: 10, maxRows: 10 }}
        placeholder={t.widgets.instructionsPlaceholder}
      />
    </WidgetCard>
  )
}
