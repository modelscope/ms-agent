import { useState } from 'react'
import { SkillCollection, type SkillImportSource } from './SkillCollection'

export function SkillsPanel({
  importing: controlled,
  onImportingChange
}: {
  importing?: SkillImportSource
  onImportingChange?: (value: SkillImportSource) => void
}) {
  const [internal, setInternal] = useState<SkillImportSource>(null)
  return (
    <SkillCollection
      scope="global"
      importing={controlled === undefined ? internal : controlled}
      onImportingChange={onImportingChange ?? setInternal}
    />
  )
}
