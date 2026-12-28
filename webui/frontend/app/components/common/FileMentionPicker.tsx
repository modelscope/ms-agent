import { Dropdown } from 'antd'
import { useEffect, useId, useMemo, useRef, useState } from 'react'
import type { ReactNode, RefObject } from 'react'
import { mentionAtCursor, mentionEntries, mentionLocation, selectMentionAtCursor } from '~/lib/fileMentions'
import { useWorkspaceFiles } from '~/lib/resources'
import { useT } from '~/lib/i18n'
import type { WorkspaceFile } from '~/lib/types'
import FolderIcon from '~/assets/icons/folder.svg?react'
import { FileTypeIcon } from './FileCard'
import type { SenderHandle } from './StableSender'

interface Props {
  children: ReactNode
  senderRef: RefObject<SenderHandle | null>
  projectId: string | null
  disabled: boolean
  atLimit: boolean
  onOpen: () => void
  canPickWorkspace?: (file: WorkspaceFile) => boolean
  onPickWorkspace: (file: WorkspaceFile) => void
  onPickExternal: (kind: 'file' | 'folder') => void
}

export function FileMentionPicker({ children, senderRef, projectId, disabled, atLimit,
  onOpen, canPickWorkspace, onPickWorkspace, onPickExternal }: Props) {
  const { t } = useT()
  const id = useId()
  const [query, setQuery] = useState<string | null>(null)
  const [index, setIndex] = useState(0)
  const [directory, setDirectory] = useState('')
  const composing = useRef(false)
  const dismissed = useRef(false)
  const list = useRef<HTMLDivElement>(null)
  const activeRow = useRef<HTMLDivElement>(null)
  const { items, failed, refresh } = useWorkspaceFiles(query !== null && !disabled ? projectId : null)
  const entries = useMemo(() => mentionEntries(items ?? [], query ?? '', directory), [items, query, directory])
  const location = mentionLocation(query ?? '', directory)
  const showExternal = !location.directory && !location.search
  const options: { name: string; parent?: string; file?: WorkspaceFile; external?: 'file' | 'folder' }[] = [
    ...(showExternal ? [
      { name: t.home.selectFile, external: 'file' as const },
      { name: t.home.selectFolder, external: 'folder' as const }
    ] : []),
    ...entries.map(file => ({ name: file.path.split('/').pop()!,
      parent: file.path.slice(0, Math.max(file.path.lastIndexOf('/'), 0)), file }))
  ]
  const active = Math.min(index, Math.max(options.length - 1, 0))
  const open = query !== null && !disabled
  const editor = () => senderRef.current?.inputElement as HTMLElement | null
  const close = () => { dismissed.current = true; setQuery(null); setDirectory('') }
  const update = () => {
    if (disabled || composing.current || dismissed.current) return
    const next = mentionAtCursor(editor())
    if (next !== query) setIndex(0)
    if (next !== null) onOpen()
    else setDirectory('')
    setQuery(next)
  }

  useEffect(() => {
    const input = editor()
    if (!input) return
    const sync = () => update()
    input.ownerDocument.addEventListener('selectionchange', sync)
    return () => input.ownerDocument.removeEventListener('selectionchange', sync)
  })

  useEffect(() => {
    const input = editor()
    if (!input) return
    if (open) {
      input.setAttribute('aria-controls', id)
      if (options.length) input.setAttribute('aria-activedescendant', `${id}-${active}`)
      input.setAttribute('aria-autocomplete', 'list')
    }
    return () => {
      input.removeAttribute('aria-controls')
      input.removeAttribute('aria-activedescendant')
      input.removeAttribute('aria-autocomplete')
    }
  }, [open, active, id, senderRef, options.length])

  useEffect(() => {
    const container = list.current
    const row = activeRow.current
    if (!container || !row) return
    const bounds = container.getBoundingClientRect()
    const item = row.getBoundingClientRect()
    if (item.top < bounds.top) container.scrollTop -= bounds.top - item.top
    else if (item.bottom > bounds.bottom) container.scrollTop += item.bottom - bounds.bottom
  }, [active, query, directory])

  const replaceQuery = (value: string) => {
    if (query === null || !selectMentionAtCursor(editor(), query)) { close(); return false }
    senderRef.current?.insert([{ type: 'text', value }], 'cursor')
    return true
  }
  const browse = (path: string) => {
    if (!projectId || !replaceQuery('@')) return
    setDirectory(path)
    setQuery('')
    setIndex(0)
  }
  const canSelect = (option: typeof options[number]) =>
    !!projectId && (option.file && canPickWorkspace ? canPickWorkspace(option.file) : !atLimit)
  const select = (picked: number) => {
    const option = options[picked]
    if (!option || !canSelect(option) || !replaceQuery('')) return
    close()
    if (option.external) onPickExternal(option.external)
    else if (option.file) onPickWorkspace(option.file)
  }
  const activate = (picked: number) => {
    const file = options[picked]?.file
    if (file?.kind === 'folder') browse(file.path)
    else select(picked)
  }

  return <Dropdown open={open} trigger={[]} placement="topLeft"
    onOpenChange={visible => { if (!visible) close() }}
    popupRender={() => <div className="w-[420px] max-w-[80vw] rounded-2xl border border-msa-line-1 bg-msa-bg-1 p-2 shadow-msa-m">
      {location.directory && <div className="mb-1 flex min-w-0 items-center gap-2 px-2 py-1">
        <button type="button" tabIndex={-1} onMouseDown={event => {
          event.preventDefault(); browse(location.directory.split('/').slice(0, -1).join('/'))
        }} className="shrink-0 cursor-pointer rounded-lg border-none bg-transparent px-1 py-1 text-xs text-msa-text-brand1 hover:bg-msa-fill-4">
          {t.home.parentFolder}
        </button>
        <span title={location.directory} className="min-w-0 truncate text-xs text-msa-text-3">{location.directory}</span>
      </div>}
      <div ref={list} id={id} role="listbox" aria-label={t.home.fileReferences}
        className="max-h-64 overflow-y-auto overscroll-contain">
        {options.map((option, position) => {
          const selectable = canSelect(option)
          const folder = option.file?.kind === 'folder' || option.external === 'folder'
          return <div key={option.file?.path ?? option.external}
            ref={active === position ? activeRow : undefined}
            id={`${id}-${position}`} role="option" aria-selected={active === position}
            aria-disabled={!projectId || (!selectable && option.file?.kind !== 'folder')}
            className={`flex w-full items-center rounded-lg text-sm ${active === position
              ? 'bg-msa-fill-4 text-msa-text-brand1' : 'text-msa-text-1 hover:bg-msa-fill-4'
            } ${showExternal && position === 2 ? 'relative mt-3 before:pointer-events-none before:absolute before:inset-x-2 before:-top-1.5 before:border-t before:border-msa-line-1' : ''}`}
            onMouseEnter={() => setIndex(position)}>
            <button type="button" tabIndex={-1} title={option.file?.path ?? option.name}
              className="flex min-w-0 flex-1 cursor-pointer items-center gap-2 border-none bg-transparent px-3 py-2 text-left text-inherit"
              onMouseDown={event => { event.preventDefault(); activate(position) }}>
              {folder ? <FolderIcon className="h-4 w-4 shrink-0" />
                : <FileTypeIcon name={option.name} className="h-4 w-4 shrink-0" />}
              <span className="min-w-0 truncate">{option.name}</span>
              {option.parent && <span className="min-w-0 flex-1 truncate text-xs text-msa-text-3">{option.parent}</span>}
              {option.file?.kind === 'folder' && <span aria-hidden="true" className="ml-auto shrink-0 text-msa-text-3">›</span>}
            </button>
            {option.file?.kind === 'folder' && <button type="button" tabIndex={-1}
              aria-label={`${t.home.addFolder}: ${option.name}`} aria-disabled={!selectable}
              onMouseDown={event => { event.preventDefault(); select(position) }}
              className={`mr-2 shrink-0 rounded-lg border-none bg-transparent px-2 py-1 text-xs ${!selectable
                ? 'cursor-not-allowed text-msa-text-disabled' : 'cursor-pointer text-msa-text-brand1 hover:bg-msa-fill-3'}`}>
              {t.resources.add}
            </button>}
          </div>
        })}
      </div>
      {/* Varying the footer height on hover moves the top-aligned menu under the pointer. */}
      {atLimit ? <div className="px-3 py-2 text-xs text-msa-text-3">{t.home.maxFilesReached}</div>
        : !projectId ? <div className="px-3 py-2 text-xs text-msa-text-3">{t.home.selectProjectForFiles}</div>
        : failed ? <button type="button" onMouseDown={event => event.preventDefault()} onClick={() => void refresh().catch(() => {})}
          className="w-full cursor-pointer border-none bg-transparent px-3 py-2 text-left text-xs text-msa-text-brand1">{t.home.retryFileList}</button>
        : !items ? <div role="status" className="px-3 py-2 text-xs text-msa-text-3">{t.home.loadingFiles}</div>
        : entries.length === 0 ? <div role="status" className="px-3 py-2 text-xs text-msa-text-3">{t.home.noMatchingFiles}</div> : null}
      <div className="mt-1 border-t border-msa-line-1 px-3 pt-2 text-xs text-msa-text-3">{t.home.filePickerKeys}</div>
    </div>}>
    <div onInputCapture={() => { dismissed.current = false; update() }}
      onClick={update} onKeyUp={event => {
        if (['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) update()
      }}
      onCompositionStartCapture={() => { composing.current = true; setQuery(null) }}
      onCompositionEndCapture={() => { composing.current = false; dismissed.current = false; update() }}
      onBlurCapture={event => { if (!event.currentTarget.contains(event.relatedTarget)) close() }}
      onKeyDownCapture={event => {
        if (!open || composing.current || event.nativeEvent.isComposing) return
        if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); close(); return }
        if (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return
        if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
          event.preventDefault(); event.stopPropagation()
          if (options.length) setIndex((active + (event.key === 'ArrowDown' ? 1 : -1) + options.length) % options.length)
        } else if (event.key === 'ArrowRight' || event.key === 'ArrowLeft') {
          event.preventDefault(); event.stopPropagation()
          if (event.key === 'ArrowRight') {
            const file = options[active]?.file
            if (file?.kind === 'folder') browse(file.path)
          } else if (location.directory) browse(location.directory.split('/').slice(0, -1).join('/'))
        } else if (event.key === 'Enter' || event.key === 'Tab') {
          event.preventDefault(); event.stopPropagation(); select(active)
        }
      }}>
      {children}
    </div>
  </Dropdown>
}
