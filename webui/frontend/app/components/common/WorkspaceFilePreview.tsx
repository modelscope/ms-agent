import { Button, Image, Tooltip } from 'antd'
import { useT } from '~/lib/i18n'
import { mediaKindFor } from '~/lib/mediaKind'
import { useFileExists } from '~/lib/workspaceFiles'
import JumpIcon from '~/assets/icons/jump.svg?react'
import { FileCard } from './FileCard'

interface Props {
  path: string
  src: string
  name?: string
  linked?: boolean
  onOpenFile?: (path: string) => void
}

export function WorkspaceFilePreview({ path, src, name, linked, onOpenFile }: Props) {
  const { t } = useT()
  const exists = useFileExists(path, true)
  const kind = mediaKindFor(path)
  const filename = path.split('/').pop() || path
  const label = name || filename
  if (!exists || !kind) {
    const card = <FileCard name={filename} deleted={!exists}
      note={!exists ? t.home.fileDeleted : undefined} />
    return exists && !linked ? (
      <a href={src} target="_blank" rel="noopener noreferrer"
        title={t.session.openInWorkspace}
        className="msa-md-file-card group/filecard inline-block w-75 max-w-full rounded-xl align-middle"
        onClick={(event) => {
          if (!onOpenFile || event.button !== 0 || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return
          event.preventDefault()
          onOpenFile(path)
        }}>
        {card}
      </a>
    ) : <div className="msa-md-file-card inline-block w-75 max-w-full align-middle">{card}</div>
  }
  return (
    <div className="relative inline-block max-w-full align-middle">
      {kind === 'image' ? (
        <Image src={src} alt={label} preview={!linked} styles={{ root: { maxWidth: '100%' } }}
          classNames={{ image: 'max-h-80 max-w-full rounded-lg object-contain' }} />
      ) : kind === 'video' ? (
        <video src={src} controls aria-label={label} className="block max-h-80 max-w-full rounded-lg" />
      ) : (
        <audio src={src} controls aria-label={label} className="block w-80 max-w-full" />
      )}
      {onOpenFile && !linked && (
        <Tooltip title={t.session.openInWorkspace}>
          <Button type="text" size="small" shape="circle"
            aria-label={t.session.openInWorkspace}
            icon={<JumpIcon className="h-4 w-4" />}
            className="!absolute right-1 top-1 !bg-msa-fill-0 !text-msa-text-2"
            onClick={() => onOpenFile(path)} />
        </Tooltip>
      )}
    </div>
  )
}
