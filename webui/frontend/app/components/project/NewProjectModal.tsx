import { App, Button, Form, Input, Modal, Radio, Tooltip } from 'antd'
import type { UploadFile } from 'antd'
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { api, ApiError } from '~/lib/api'
import { dispatchWorkspaceChanged } from '~/lib/events'
import { collectDroppedFiles } from '~/lib/dropFiles'
import { useHosted } from '~/lib/hosted'
import { useAgentSettings } from '~/lib/resources'
import { useT } from '~/lib/i18n'
import type { MemoryBackend, Project } from '~/lib/types'
import UploadIcon from '~/assets/icons/upload.svg?react'
import {
  MEMORY_MODEL_DEFAULTS,
  MemoryModelConfig,
  memoryModelErrors,
  type MemoryModelErrors,
  type MemoryModelValue
} from './MemoryModelConfig'
import { MsaSwitch } from '../common/MsaSwitch'
import { MsaButton } from '../common/MsaButton'
import CloseIcon from '~/assets/icons/close.svg?react'
import { FileTypeIcon } from '~/components/common/FileCard'

interface Props {
  open: boolean
  project?: Project
  onClose: () => void
  onCreated: (project: Project) => void
  onUpdated?: (project: Project) => void
}

interface FormValues {
  name: string
  instructions: string
  local_path: string
}

export function NewProjectModal({
  open,
  project,
  onClose,
  onCreated,
  onUpdated
}: Props) {
  const { t } = useT()
  const { message, modal } = App.useApp()
  // Hosted: the project always lands in the server's data directory, so there is
  // no location to choose and none worth showing.
  const hosted = useHosted()
  const { items: settings, refresh: refreshSettings } = useAgentSettings()
  const settingsRef = useRef(settings)
  settingsRef.current = settings
  const [form] = Form.useForm<FormValues>()
  const [memoryEnabled, setMemoryEnabled] = useState(true)
  const [memoryBackend, setMemoryBackend] = useState<MemoryBackend>('file')
  const [memoryModels, setMemoryModels] = useState<MemoryModelValue>(
    MEMORY_MODEL_DEFAULTS
  )
  // Invalid memory-model fields, set on a blocked submit and cleared the moment
  // the user edits the group (so the red state tracks the current input).
  const [memoryErrors, setMemoryErrors] = useState<MemoryModelErrors>({})
  // Editing a project whose memory was ever enabled: the backend is frozen.
  // Creating always starts unlocked — the lock is applied server-side the
  // moment the project is saved with memory on.
  const [createdProject, setCreatedProject] = useState<Project | null>(null)
  const backendLocked = !!(createdProject ?? project)?.memory_backend_locked
  const retainedProject = useRef<Project | null>(null)
  const [files, setFiles] = useState<UploadFile[]>([])
  const [submitting, setSubmitting] = useState(false)
  const formRevision = useRef(0)
  const pendingSubmit = useRef<number | null>(null)
  const fileRequest = useRef(0)
  const instructionRequest = useRef(0)
  const instructionRead = useRef(false)
  const instructionBaseline = useRef<string | null>(project ? null : '')
  const instructionConfirmation = useRef<{ destroy: () => void } | null>(null)
  const cancelInstructionConfirmation = useRef<(() => void) | null>(null)
  const instructionEdited = useRef(false)
  const memoryEdited = useRef({ enabled: false, backend: false, models: false })
  const [instructionStatus, setInstructionStatus] = useState<'loading' | 'loaded' | 'failed'>('loading')
  const projectRef = useRef(project)
  projectRef.current = project
  useLayoutEffect(() => {
    formRevision.current++
    instructionRequest.current++
    instructionRead.current = false
    instructionBaseline.current = project ? null : ''
    instructionEdited.current = false
    memoryEdited.current = { enabled: false, backend: false, models: false }
    if (open && !project) {
      // A new create form must not inherit memory state from the last lifetime.
      setMemoryEnabled(true)
      setMemoryBackend('file')
      setMemoryModels(MEMORY_MODEL_DEFAULTS)
    }
    setInstructionStatus(project?.id ? 'loading' : 'loaded')
    pendingSubmit.current = null
    setSubmitting(false)
    setCreatedProject(null)
    retainedProject.current = null
    return () => {
      formRevision.current++
      cancelInstructionConfirmation.current?.()
      instructionConfirmation.current?.destroy()
      instructionConfirmation.current = null
      cancelInstructionConfirmation.current = null
    }
  }, [open, project?.id])

  const loadInstruction = useCallback((projectId: string) => {
    if (pendingSubmit.current !== null) return
    const revision = formRevision.current
    const request = ++instructionRequest.current
    setInstructionStatus('loading')
    api.getInstruction(`project:${projectId}`, { silent: true, fresh: true })
      .then((ins) => {
        if (revision !== formRevision.current || request !== instructionRequest.current) return
        instructionRead.current = true
        instructionBaseline.current = ins.content ?? ''
        setInstructionStatus('loaded')
        // A slow initial read (or retry) must not replace explicit user input.
        if (!instructionEdited.current) form.setFieldsValue({ instructions: ins.content ?? '' })
      })
      .catch(() => {
        if (revision === formRevision.current && request === instructionRequest.current) {
          setInstructionStatus('failed')
        }
      })
  }, [form])
  const fileInputRef = useRef<HTMLInputElement>(null)
  const folderInputRef = useRef<HTMLInputElement>(null)
  // Callback ref: set webkitdirectory the moment the input appears in the DOM
  // (antd Modal renders content lazily via portal, so a one-time useEffect on
  // mount misses the timing).
  const folderRef = (el: HTMLInputElement | null) => {
    folderInputRef.current = el
    if (el) {
      el.setAttribute('webkitdirectory', '')
      el.setAttribute('directory', '')
    }
  }

  const isEditing = !!project
  const applyMetadata = useCallback((value: Project) => {
    form.setFieldsValue({ name: value.name, local_path: value.local_path ?? '' })
    setMemoryEnabled(value.memory_enabled ?? true)
    setMemoryBackend(value.memory_backend ?? 'file')
    setMemoryModels({
      memory_llm_provider_id: value.memory_llm_provider_id ?? null,
      memory_llm_model: value.memory_llm_model ?? null,
      memory_embed_mode: value.memory_embed_mode ?? 'provider',
      memory_embed_provider_id: value.memory_embed_provider_id ?? null,
      memory_embed_model: value.memory_embed_model ?? null,
      memory_recall_top_k: value.memory_recall_top_k ?? null
    })
  }, [form])

  useEffect(() => {
    if (!open) return
    setMemoryErrors({})
    let active = true
    const revision = formRevision.current
    const project = projectRef.current
    if (project) {
      // Edit mode: load existing project data
      applyMetadata(project)
      setFiles([])
      form.setFieldsValue({ instructions: '' })
      loadInstruction(project.id)
    } else {
      // Seed before the asynchronous defaults arrive, never over typed input.
      setFiles([])
      form.setFieldsValue({ name: '', instructions: '', local_path: '' })
      // Create mode: reset form with default settings
      const defaults = settingsRef.current
        ? Promise.resolve(settingsRef.current)
        : refreshSettings()
      defaults.then((s) => {
        if (!active || revision !== formRevision.current || pendingSubmit.current !== null || retainedProject.current) return
        if (!memoryEdited.current.enabled) setMemoryEnabled(s.default_memory_enabled)
        if (!memoryEdited.current.backend) setMemoryBackend(s.default_memory_backend ?? 'file')
        if (!memoryEdited.current.models) setMemoryModels({
          memory_llm_provider_id: s.memory_llm_provider_id ?? null,
          memory_llm_model: s.memory_llm_model ?? null,
          memory_embed_mode: s.memory_embed_mode ?? 'provider',
          memory_embed_provider_id: s.memory_embed_provider_id ?? null,
          memory_embed_model: s.memory_embed_model ?? null,
          memory_recall_top_k: s.memory_recall_top_k ?? null
        })
      }).catch(() => {})
    }
    return () => { active = false }
    // A refresh of the same project's metadata is not a new form lifetime.
  }, [open, project?.id, form, loadInstruction, refreshSettings, applyMetadata])

  const submit = async () => {
    if (!open || pendingSubmit.current !== null) return
    const revision = formRevision.current
    const writeInstruction = instructionRead.current || instructionEdited.current
    pendingSubmit.current = revision
    fileRequest.current++ // Invalidate folder walks started before this submission.
    setSubmitting(true)
    try {
      const v = await form.validateFields().catch(() => null)
      if (!v || revision !== formRevision.current) return
      let expectedContent = instructionBaseline.current
      const saveInstruction = project ? writeInstruction : instructionEdited.current || !!v.instructions.trim()
      // Unknown content is not an empty baseline, even if the user has typed.
      if (saveInstruction && expectedContent === null) return
      const existing = retainedProject.current ?? project
      const backend = existing?.memory_backend_locked ? existing.memory_backend ?? 'file' : memoryBackend
      // Reopening may admit an already configured project with different metadata.
      const changes = {
        ...(v.name !== existing?.name ? { name: v.name } : {}),
        ...(memoryEnabled !== (existing?.memory_enabled ?? true) ? { memory_enabled: memoryEnabled } : {}),
        ...(!existing?.memory_backend_locked && memoryEnabled && backend !== (existing?.memory_backend ?? 'file')
          ? { memory_backend: backend } : {}),
        ...(memoryEnabled && backend === 'vector' ? Object.fromEntries(Object.entries(memoryModels)
          .filter(([key, value]) => value !== (existing?.[key as keyof Project] ?? (key === 'memory_embed_mode' ? 'provider' : null)))) : {})
      }
      const memoryChanged = !existing || !existing.memory_enabled ||
        Object.keys(changes).some(key => key.startsWith('memory_') && key !== 'memory_recall_top_k')
      if (memoryEnabled && backend === 'vector' && memoryChanged) {
        const errs = memoryModelErrors(memoryModels)
        if (Object.keys(errs).length > 0) {
          setMemoryErrors(errs)
          message.error(t.personalization.memoryModelIncomplete)
          return
        }
        const checked = await api.checkMemoryModels({ ...memoryModels, probe: true }).catch(() => {
          if (revision === formRevision.current) message.error(t.personalization.memoryCheckFailed)
          return null
        })
        if (!checked || revision !== formRevision.current) return
        if (!checked.valid) {
          message.error(checked.errors.map((e) => e.message).join('\n'))
          return
        }
      }
      const saved = existing
        ? (Object.keys(changes).length ? await api.updateProject(existing.id, changes) : existing)
        : await api.createProject({
          name: v.name,
          ...(hosted ? {} : { local_path: v.local_path }),
          memory_enabled: memoryEnabled,
          memory_backend: memoryEnabled ? memoryBackend : 'file',
          ...(memoryEnabled && memoryBackend === 'vector' ? memoryModels : {})
        })
      if (revision !== formRevision.current) return
      retainedProject.current = saved
      setCreatedProject(saved)
      // Retain unfinished content while adopting the server's metadata for retries.
      applyMetadata(saved)
      if (saveInstruction && expectedContent !== null) {
        const content = v.instructions.trim()
        const scope = `project:${saved.id}` as const
        while (revision === formRevision.current) {
          try {
            await api.putInstruction(scope, content, expectedContent, { silent: [409] })
            if (revision !== formRevision.current) return
            instructionBaseline.current = content
            break
          } catch (error) {
            if (!(error instanceof ApiError) || error.status !== 409) throw error
            if (revision !== formRevision.current) return
            const latest = await api.getInstruction(scope, { fresh: true })
            if (revision !== formRevision.current) return
            const overwrite = await new Promise<boolean>((resolve) => {
              const cancel = () => resolve(false)
              cancelInstructionConfirmation.current = cancel
              const dialog = modal.confirm({
                title: t.widgets.documentConflictTitle,
                content: t.widgets.documentConflictHint,
                okText: t.resources.jsonOverwrite,
                cancelText: t.projects.cancel,
                onOk: () => resolve(revision === formRevision.current),
                onCancel: cancel,
                afterClose: () => {
                  if (instructionConfirmation.current === dialog) {
                    instructionConfirmation.current = null
                    cancelInstructionConfirmation.current = null
                  }
                  cancel()
                }
              })
              instructionConfirmation.current = dialog
            })
            if (!overwrite || revision !== formRevision.current) return
            expectedContent = latest.content
          }
        }
      }
      if (revision !== formRevision.current) return
      const selected = files.filter((f) => f.originFileObj)
      const uploads = await Promise.allSettled(selected.map((f) =>
        api.uploadWorkspaceFile(saved.id, f.originFileObj!, f.originFileObj!.webkitRelativePath || f.name)
      ))
      if (uploads.some((result) => result.status === 'fulfilled')) {
        dispatchWorkspaceChanged(undefined, saved.id, false)
      }
      if (revision !== formRevision.current) return
      const failed = new Set(selected.filter((_, index) => uploads[index].status === 'rejected').map((f) => f.uid))
      setFiles((prev) => prev.filter((f) => failed.has(f.uid)))
      if (failed.size > 0) return
      form.resetFields()
      if (project) onUpdated?.(saved)
      else onCreated(saved)
    } catch {
      // Successful project creation is retained for retrying unfinished writes.
    } finally {
      if (revision === formRevision.current) {
        pendingSubmit.current = null
        setSubmitting(false)
      }
    }
  }

  const guardPendingEdit = (event: React.SyntheticEvent) => {
    if (pendingSubmit.current === null) return
    // Keep keyboard navigation to Cancel and the modal's Escape dismissal.
    if ('key' in event && (event.key === 'Escape' || event.key === 'Tab')) return
    event.preventDefault()
    event.stopPropagation()
  }

  return (
    <Modal
      open={open}
      title={isEditing ? t.projects.editTitle : t.projects.createTitle}
      onCancel={() => {
        formRevision.current++
        cancelInstructionConfirmation.current?.()
        instructionConfirmation.current?.destroy()
        onClose()
      }}
      onOk={submit}
      okText={isEditing ? t.projects.save : t.projects.create}
      cancelText={t.projects.cancel}
      confirmLoading={submitting}
      destroyOnHidden
      width={520}
    >
      <Form
        form={form}
        layout="vertical"
        disabled={submitting}
        className="!mt-4"
        // The ref closes the event window before the disabled render commits.
        onClickCapture={guardPendingEdit}
        onKeyDownCapture={guardPendingEdit}
        onBeforeInputCapture={guardPendingEdit}
        onPasteCapture={guardPendingEdit}
        onChangeCapture={guardPendingEdit}
        onValuesChange={(changed) => {
          if (pendingSubmit.current !== null) return
          if ('instructions' in changed) instructionEdited.current = true
        }}
      >
        <Form.Item
          label={`${t.projects.nameLabel}`}
          name="name"
          rules={[{ required: true }]}
        >
          <Input placeholder={t.projects.namePlaceholder} autoFocus />
        </Form.Item>

        <Form.Item
          label={t.newProject.instructionsLabel}
          name="instructions"
          validateStatus={instructionStatus === 'failed' ? 'error' : undefined}
          help={isEditing && instructionStatus === 'failed' ? (
            <span role="alert">
              {t.errors.requestFailed}{' '}
              <Button type="link" size="small" onClick={() => loadInstruction(project.id)}>
                {t.skillManagement.retry}
              </Button>
            </span>
          ) : undefined}
        >
          <Input.TextArea
            rows={3}
            placeholder={t.newProject.instructionsPlaceholder}
            classNames={{ textarea: 'resize-none' }}
          />
        </Form.Item>

        <Form.Item label={t.newProject.addFilesLabel}>
          {/* Unified drop zone: accepts file & folder drops + two pick buttons */}
          <div
            aria-disabled={submitting}
            className="flex cursor-pointer flex-col items-center gap-3 rounded-lg border border-dashed border-msa-line-2 bg-msa-fill-1 px-4 py-8 transition-colors hover:border-msa-purple-5"
            onClick={() => { if (pendingSubmit.current === null) fileInputRef.current?.click() }}
            onDragOver={(e) => {
              e.preventDefault()
              e.dataTransfer.dropEffect = pendingSubmit.current === null ? 'copy' : 'none'
            }}
            onDrop={async (e) => {
              e.preventDefault()
              e.stopPropagation()
              if (pendingSubmit.current !== null) return
              const revision = formRevision.current
              const request = fileRequest.current
              // Folders are walked (see lib/dropFiles): `dataTransfer.files`
              // would report a dropped directory as one unreadable entry.
              const entries = await collectDroppedFiles(e.dataTransfer)
              if (pendingSubmit.current !== null || revision !== formRevision.current ||
                request !== fileRequest.current || entries.length === 0) return
              const dropped = entries.map(({ file, path }) => ({
                uid: `${path}-${file.lastModified}-${Math.random()}`,
                name: path,
                size: file.size,
                status: 'done' as const,
                originFileObj: file
              }))
              setFiles((prev) => [...prev, ...(dropped as UploadFile[])])
            }}
          >
            <UploadIcon className="h-8 w-8 text-msa-text-3" />
            <p className="m-0 text-xs text-msa-text-3">
              {t.newProject.dropZoneTip}
            </p>
            <div className="flex gap-3" onClick={(e) => e.stopPropagation()}>
              <Button
                className="rounded-sm"
                disabled={submitting}
                onClick={() => { if (pendingSubmit.current === null) fileInputRef.current?.click() }}
              >
                {t.workspace.uploadFile}
              </Button>
              <Button
                className="rounded-sm"
                disabled={submitting}
                onClick={() => { if (pendingSubmit.current === null) folderInputRef.current?.click() }}
              >
                {t.workspace.uploadFolder}
              </Button>
            </div>
          </div>
          {/* Hidden file inputs */}
          <input
            ref={fileInputRef}
            type="file"
            disabled={submitting}
            multiple
            className="hidden"
            onChange={(e) => {
              if (pendingSubmit.current !== null) { e.target.value = ''; return }
              if (!e.target.files) return
              const selected = Array.from(e.target.files).map(
                (file) =>
                  ({
                    uid: `${file.name}-${file.lastModified}-${Math.random()}`,
                    name: file.webkitRelativePath || file.name,
                    size: file.size,
                    status: 'done',
                    originFileObj: file
                  }) as UploadFile
              )
              setFiles((prev) => [...prev, ...selected])
              e.target.value = ''
            }}
          />
          <input
            ref={folderRef}
            type="file"
            disabled={submitting}
            className="hidden"
            onChange={(e) => {
              if (pendingSubmit.current !== null) { e.target.value = ''; return }
              if (!e.target.files) return
              const selected = Array.from(e.target.files).map(
                (file) =>
                  ({
                    uid: `${file.name}-${file.lastModified}-${Math.random()}`,
                    name: file.webkitRelativePath || file.name,
                    size: file.size,
                    status: 'done',
                    originFileObj: file
                  }) as UploadFile
              )
              setFiles((prev) => [...prev, ...selected])
              e.target.value = ''
            }}
          />
          {files.length > 0 && (
            <div className="mt-2 max-h-[200px] space-y-1 overflow-y-auto">
              {files.map((f) => (
                <div
                  key={f.uid}
                  className="flex items-center gap-2 rounded-lg border border-msa-line-1 bg-msa-fill-1 px-3 py-2 text-xs"
                >
                  <FileTypeIcon name={f.name} className="h-4 w-4" />
                  <span className="flex-1 truncate text-msa-text-1">
                    {f.name}
                  </span>
                  <Tooltip title={t.resources.remove}>
                    <Button
                      type="text"
                      size="small"
                      icon={<CloseIcon className="h-3.5 w-3.5" />}
                      disabled={submitting}
                      onClick={() => {
                        if (pendingSubmit.current !== null) return
                        setFiles((prev) => prev.filter((x) => x.uid !== f.uid))
                      }}
                    />
                  </Tooltip>
                </div>
              ))}
            </div>
          )}
        </Form.Item>

        {/* Project location. Read-only when editing: the directory IS the
            project's identity and holds all of its data, and nothing moves it on
            disk, so a changed path would point at a directory without the
            project's sessions/workspace/memory (the server rejects it too).

            Absent entirely when hosted — naming a directory on a machine the
            user cannot see is not a choice they are able to make. */}
        {!hosted && (
          <>
            <Form.Item
              label={t.newProject.locationLabel}
              name="local_path"
              className="!mb-0"
            >
              <Input
                placeholder={t.newProject.locationPlaceholder}
                readOnly={isEditing || !!createdProject}
                disabled={isEditing || !!createdProject || submitting}
              />
            </Form.Item>
            {/* Hint styled like the memory-backend one below rather than antd's
                `extra`, which renders at the body font size and sits flush against
                the field. */}
            <div className="mt-1.5 mb-6 text-xs text-msa-text-3">
              {isEditing
                ? t.newProject.locationLockedHint
                : t.newProject.locationHint}
            </div>
          </>
        )}

        {/* Memory toggle section */}
        <div className="mb-2">
          <div className="text-sm font-medium text-msa-text-1 mb-2">
            {t.newProject.memoryTitle}
          </div>
          <div className="flex items-center gap-2">
            <span className="text-sm text-msa-text-2">
              {t.newProject.memoryDesc}
            </span>
            <MsaSwitch checked={memoryEnabled} disabled={submitting} onChange={(enabled) => {
              if (pendingSubmit.current !== null) return
              memoryEdited.current.enabled = true
              setMemoryEnabled(enabled)
              setMemoryErrors({})
            }} />
          </div>

          {memoryEnabled && (
            <>
              <div className="mt-3 flex items-center gap-3">
                <span className="text-sm text-msa-text-2">
                  {t.newProject.memoryBackendLabel}
                </span>
                <Radio.Group
                  value={memoryBackend}
                  disabled={backendLocked || submitting}
                  onChange={(e) => {
                    if (pendingSubmit.current !== null || backendLocked || retainedProject.current?.memory_backend_locked) return
                    memoryEdited.current.backend = true
                    setMemoryBackend(e.target.value)
                    setMemoryErrors({})
                  }}
                >
                  <Radio value="file">{t.newProject.backendFile}</Radio>
                  <Radio value="vector">{t.newProject.backendVector}</Radio>
                </Radio.Group>
              </div>
              <div className="mt-1.5 text-xs text-msa-text-3">
                {backendLocked
                  ? t.newProject.memoryBackendLockedHint
                  : t.newProject.memoryBackendHint}
              </div>
              {memoryBackend === 'vector' && (
                <div className="mt-4 border-t border-msa-line-1 pt-4">
                  <MemoryModelConfig
                    value={memoryModels}
                    errors={memoryErrors}
                    disabled={submitting}
                    onChange={(patch, source) => {
                      if (pendingSubmit.current !== null) return
                      if (source !== 'normalize') memoryEdited.current.models = true
                      setMemoryModels((cur) => ({ ...cur, ...patch }))
                      setMemoryErrors({})
                    }}
                  />
                  {isEditing &&
                    backendLocked &&
                    project?.memory_backend === 'vector' &&
                    (memoryModels.memory_embed_mode !==
                      (project.memory_embed_mode ?? 'provider') ||
                      memoryModels.memory_embed_provider_id !==
                        (project.memory_embed_provider_id ?? null) ||
                      memoryModels.memory_embed_model !==
                        (project.memory_embed_model ?? null)) && (
                      <div className="mt-2 text-xs text-msa-text-danger">
                        {t.newProject.embedChangeWarn}
                      </div>
                    )}
                </div>
              )}
            </>
          )}
        </div>
      </Form>
    </Modal>
  )
}
