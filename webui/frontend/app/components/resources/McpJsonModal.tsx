import { App, Button, Modal } from 'antd'
import { useLayoutEffect, useMemo, useRef, useState } from 'react'
import { CodeEditor } from '~/components/common/CodeEditor'
import { api, ApiError } from '~/lib/api'
import { useT } from '~/lib/i18n'
import { invalidateResources } from '~/lib/resources'
import type { Mcp, Scope } from '~/lib/types'
import { fromMcpServers, toMcpServers } from './mcpJson'
import { ScopeBadge } from './ScopeBadge'

interface McpJsonModalProps {
  open: boolean
  scope: Scope
  scopeBadge?: string
  items: Mcp[] | null
  /** Notification only; closing is owned by the guarded onClose path. */
  onSaved?: () => void
  onClose: () => void
}

function orderedValue(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(orderedValue)
  if (value && typeof value === 'object') {
    return Object.fromEntries(Object.entries(value).sort(([a], [b]) => a.localeCompare(b))
      .map(([key, item]) => [key, orderedValue(item)]))
  }
  return value
}

function snapshot(items: Mcp[]) {
  const servers = items.map((m) => ({
    name: m.name,
    scope: m.scope,
    description: m.description ?? '',
    transport: m.transport === 'streamable_http' ? 'http' as const : m.transport,
    endpoint: m.endpoint,
    enabled: m.enabled,
    env: m.env ?? {},
    headers: m.headers ?? {},
    startup_timeout: m.startup_timeout ?? null
  }))
  const signature = JSON.stringify(orderedValue(servers))
  return {
    text: JSON.stringify(toMcpServers(items), null, 2),
    servers: JSON.parse(signature) as typeof servers,
    signature
  }
}

type Snapshot = ReturnType<typeof snapshot>

export function McpJsonModal({
  open,
  scope,
  scopeBadge,
  items,
  onSaved,
  onClose
}: McpJsonModalProps) {
  const { t } = useT()
  const { message, modal } = App.useApp()
  const original = useMemo(() => items === null ? null : snapshot(items), [items])
  const [text, setText] = useState(original?.text ?? '')
  const [baseline, setBaseline] = useState(original)
  const [latest, setLatest] = useState(original)
  const [serverConflict, setServerConflict] = useState(false)
  const [saving, setSaving] = useState(false)
  const [reloading, setReloading] = useState(false)
  const [checkingConflict, setCheckingConflict] = useState(false)
  const draftRef = useRef(text)
  const baselineRef = useRef<Snapshot | null>(original)
  const latestRef = useRef<Snapshot | null>(original)
  const conflictRef = useRef(false)
  const activeScope = useRef(scope)
  const editorOpen = useRef(false)
  const editRevision = useRef(0)
  const editorRevision = useRef(0)
  const pendingWrites = useRef(new Set<Scope>())
  const pendingReload = useRef<symbol | null>(null)
  const pendingConflict = useRef<symbol | null>(null)
  const conflictModal = useRef<{ destroy: () => void } | null>(null)

  const dismissConflict = () => {
    pendingConflict.current = null
    conflictModal.current?.destroy()
    conflictModal.current = null
    setCheckingConflict(false)
  }

  const adopt = (next: Snapshot | null) => {
    baselineRef.current = next
    setBaseline(next)
    draftRef.current = next?.text ?? ''
    setText(draftRef.current)
    conflictRef.current = false
    setServerConflict(false)
  }

  useLayoutEffect(() => {
    const changedScope = activeScope.current !== scope
    const reopened = open && !editorOpen.current
    if (changedScope || reopened || open !== editorOpen.current) {
      editRevision.current++
      editorRevision.current++
      dismissConflict()
    }
    activeScope.current = scope
    editorOpen.current = open
    latestRef.current = original
    setLatest(original)
    if (changedScope || reopened) {
      pendingReload.current = null
      setReloading(false)
      adopt(original)
    } else if (open && !pendingWrites.current.has(scope) && !pendingReload.current
      && !conflictRef.current && draftRef.current === (baselineRef.current?.text ?? '')) {
      adopt(original)
    }
    setSaving(pendingWrites.current.has(scope))
  }, [open, scope, original?.signature])

  useLayoutEffect(() => () => {
    editorOpen.current = false
    editRevision.current++
    editorRevision.current++
    pendingConflict.current = null
    conflictModal.current?.destroy()
  }, [])

  const changeDraft = (next: string) => {
    if (next !== draftRef.current) editRevision.current++
    draftRef.current = next
    setText(next)
  }

  const closeEditor = () => {
    editorOpen.current = false
    editRevision.current++
    editorRevision.current++
    dismissConflict()
    onClose()
  }

  const dirty = text !== (baseline?.text ?? '')
  const conflict = serverConflict || (baseline !== null && latest !== null
    && baseline.signature !== latest.signature)
  const unavailable = items === null || baseline === null || latest === null

  const reset = () => {
    const revision = editRevision.current
    const editor = editorRevision.current
    const currentEditor = () => editorOpen.current && activeScope.current === scope
      && editorRevision.current === editor
    modal.confirm({
      title: t.resources.jsonReload,
      content: t.resources.jsonResetConfirm,
      okText: t.resources.jsonReload,
      cancelText: t.resources.cancel,
      onOk: async () => {
        if (!editorOpen.current || activeScope.current !== scope || editRevision.current !== revision
          || pendingWrites.current.has(scope) || pendingReload.current || pendingConflict.current) return
        const request = Symbol()
        pendingReload.current = request
        setReloading(true)
        try {
          const fresh = await api.listMcps(scope, { fresh: true })
          if (!currentEditor()) return
          const next = snapshot(fresh)
          latestRef.current = next
          setLatest(next)
          if (editRevision.current === revision) {
            editRevision.current++
            adopt(next)
          }
          invalidateResources({ kind: 'mcps', scopes: [scope] })
        } catch (e) {
          if (currentEditor()) {
            latestRef.current = null
            setLatest(null)
          }
          throw e
        } finally {
          if (pendingReload.current === request) {
            pendingReload.current = null
            setReloading(false)
          }
        }
      }
    })
  }

  const persist = async (expected: Snapshot) => {
    if (!editorOpen.current || activeScope.current !== scope
      || pendingWrites.current.has(scope) || pendingReload.current) return false
    const revision = editRevision.current
    const editor = editorRevision.current
    const submittedLatest = latestRef.current
    let parsed
    try {
      parsed = fromMcpServers(draftRef.current)
    } catch (e) {
      message.error(`${t.resources.jsonInvalid} (${(e as Error).message})`)
      return
    }
    pendingWrites.current.add(scope)
    setSaving(true)
    try {
      const saved = await api.replaceMcps(
        scope,
        parsed.map((m) => ({ ...m, scope })),
        expected.servers,
        { silent: [409] }
      )
      if (activeScope.current !== scope || !editorOpen.current || editorRevision.current !== editor) return
      const next = snapshot(saved)
      baselineRef.current = next
      setBaseline(next)
      // Advance our write's baseline without consuming newer drafts or external snapshots.
      if (latestRef.current && (latestRef.current.signature === submittedLatest?.signature
        || latestRef.current.signature === next.signature)) {
        latestRef.current = next
        setLatest(next)
        conflictRef.current = false
        setServerConflict(false)
      }
      onSaved?.()
      if (editRevision.current === revision && latestRef.current?.signature === next.signature
        && !conflictRef.current) {
        closeEditor()
      }
    } catch (e) {
      if (e instanceof ApiError && e.status === 409 && activeScope.current === scope
        && editorOpen.current && editorRevision.current === editor) {
        conflictRef.current = true
        setServerConflict(true)
        return true
      }
    } finally {
      pendingWrites.current.delete(scope)
      if (activeScope.current === scope) setSaving(false)
    }
    return false
  }

  const confirmConflict = async () => {
    if (!baselineRef.current || !editorOpen.current || activeScope.current !== scope
      || pendingWrites.current.has(scope) || pendingReload.current || pendingConflict.current) return
    const request = Symbol()
    const editor = editorRevision.current
    const currentEditor = () => editorOpen.current && activeScope.current === scope
      && editorRevision.current === editor
    pendingConflict.current = request
    setCheckingConflict(true)
    conflictRef.current = true
    setServerConflict(true)
    try {
      const next = snapshot(await api.listMcps(scope, { fresh: true }))
      if (!currentEditor() || pendingConflict.current !== request) return
      latestRef.current = next
      setLatest(next)
      const revision = editRevision.current
      const dismiss = () => {
        if (pendingConflict.current === request) dismissConflict()
      }
      const dialog = modal.confirm({
        title: t.resources.jsonConflictTitle,
        content: t.resources.jsonOverwriteConfirm,
        okText: t.resources.jsonOverwrite,
        okButtonProps: { danger: true },
        cancelText: t.resources.cancel,
        onCancel: dismiss,
        footer: (_, { OkBtn, CancelBtn }) => (
          <>
            <CancelBtn />
            <Button onClick={() => {
              if (!editorOpen.current || activeScope.current !== scope || editRevision.current !== revision
                || pendingConflict.current !== request) { dismiss(); return }
              dismiss()
              reset()
            }}>{t.resources.jsonReload}</Button>
            <OkBtn />
          </>
        ),
        onOk: async () => {
          if (!editorOpen.current || activeScope.current !== scope || editRevision.current !== revision
            || pendingConflict.current !== request) { dismiss(); return }
          if (!latestRef.current || latestRef.current.signature !== next.signature) {
            dismiss()
            await confirmConflict()
            return
          }
          const again = await persist(next)
          dismiss()
          if (again && currentEditor()) await confirmConflict()
        }
      })
      conflictModal.current = dialog
    } catch {
      if (currentEditor() && pendingConflict.current === request) {
        latestRef.current = null
        setLatest(null)
        dismissConflict()
      }
    } finally {
      if (currentEditor() && pendingConflict.current === request) setCheckingConflict(false)
    }
  }

  const save = async () => {
    const expected = baselineRef.current
    if (!expected || !editorOpen.current || activeScope.current !== scope
      || pendingWrites.current.has(scope) || pendingReload.current || pendingConflict.current) return
    if (conflictRef.current || (latestRef.current && expected.signature !== latestRef.current.signature)) {
      await confirmConflict()
      return
    }
    if (items === null || !latestRef.current) return
    if (await persist(expected)) await confirmConflict()
  }

  return (
    <Modal
      open={open}
      onCancel={closeEditor}
      title={
        <div className="flex items-center gap-2">
          <span>{t.resources.viaJson}</span>
          <ScopeBadge>{scopeBadge}</ScopeBadge>
        </div>
      }
      footer={
        <>
          <Button onClick={closeEditor}>{t.resources.cancel}</Button>
          <Button disabled={(!dirty && !conflict && !unavailable) || saving || reloading || checkingConflict}
            loading={reloading} onClick={reset}>
            {t.resources.jsonReload}
          </Button>
          <Button
            type="primary"
            loading={saving || checkingConflict}
            disabled={baseline === null || (unavailable && !conflict) || (!dirty && !conflict)
              || saving || reloading || checkingConflict}
            onClick={save}
          >
            {t.resources.jsonSave}
          </Button>
        </>
      }
      destroyOnHidden
      width={720}
    >
      {conflict || unavailable ? (
        <div role="alert" className="mb-3 text-msa-text-2">
          {conflict ? t.resources.jsonConflict : t.resources.jsonUnavailable}
        </div>
      ) : null}
      <div className="overflow-hidden rounded-xl border border-msa-line-1">
        <CodeEditor
          value={text}
          onChange={changeDraft}
          language="json"
          height={460}
        />
      </div>
    </Modal>
  )
}
