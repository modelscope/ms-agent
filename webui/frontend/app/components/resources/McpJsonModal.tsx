import { App, Button, Modal } from 'antd'
import { useLayoutEffect, useMemo, useRef, useState } from 'react'
import { CodeEditor } from '~/components/common/CodeEditor'
import { api } from '~/lib/api'
import { confirmDocumentOverwrite } from '~/lib/documentConflict'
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
  return { text: JSON.stringify(toMcpServers(items), null, 2), servers }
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
  const { message, modal, notification } = App.useApp()
  const original = useMemo(() => items === null ? null : snapshot(items), [items])
  const [text, setText] = useState(original?.text ?? '')
  const [baseline, setBaseline] = useState<Snapshot | null>(original)
  const [saving, setSaving] = useState(false)
  const [reloading, setReloading] = useState(false)
  const draftRef = useRef(text)
  const baselineRef = useRef<Snapshot | null>(original)
  const latestRef = useRef<Snapshot | null>(null)
  const activeScope = useRef(scope)
  const editorOpen = useRef(false)
  const pendingWrite = useRef(false)
  const confirmation = useRef<{ destroy: () => void } | null>(null)

  const adopt = (next: Snapshot | null) => {
    baselineRef.current = next
    setBaseline(next)
    draftRef.current = next?.text ?? ''
    setText(draftRef.current)
  }

  useLayoutEffect(() => {
    const changedScope = activeScope.current !== scope
    const reopened = open && !editorOpen.current
    activeScope.current = scope
    editorOpen.current = open
    if (changedScope || reopened) {
      adopt(original)
    } else if (open && !pendingWrite.current
      && draftRef.current === (baselineRef.current?.text ?? '')) {
      adopt(original)
    }
  }, [open, scope, original])

  useLayoutEffect(() => () => {
    editorOpen.current = false
    confirmation.current?.destroy()
    confirmation.current = null
  }, [])

  const closeEditor = () => {
    editorOpen.current = false
    confirmation.current?.destroy()
    confirmation.current = null
    onClose()
  }

  const dirty = text !== (baseline?.text ?? '')
  const unavailable = items === null || baseline === null

  const reset = () => {
    modal.confirm({
      focusable: { autoFocusButton: 'cancel' },
      title: t.resources.jsonReload,
      content: t.resources.jsonResetConfirm,
      okText: t.resources.jsonReload,
      cancelText: t.resources.cancel,
      onOk: async () => {
        if (!editorOpen.current || activeScope.current !== scope || pendingWrite.current) return
        setReloading(true)
        try {
          const fresh = await api.listMcps(scope, { fresh: true })
          if (!editorOpen.current || activeScope.current !== scope) return
          adopt(snapshot(fresh))
          invalidateResources({ kind: 'mcps', scopes: [scope] })
        } finally {
          if (activeScope.current === scope) setReloading(false)
        }
      }
    })
  }

  const save = async () => {
    const expected = baselineRef.current
    if (!expected || !editorOpen.current || activeScope.current !== scope
      || pendingWrite.current || confirmation.current || reloading) return
    let parsed
    try {
      parsed = fromMcpServers(draftRef.current)
    } catch (e) {
      message.error(`${t.resources.jsonInvalid} (${(e as Error).message})`)
      return
    }
    const sentText = draftRef.current
    const servers = parsed.map((m) => ({ ...m, scope }))
    const isCurrent = () => editorOpen.current && activeScope.current === scope
    const accept = (saved: Mcp[]) => {
      if (!isCurrent()) return
      const next = snapshot(saved)
      baselineRef.current = next
      setBaseline(next)
      onSaved?.()
      if (draftRef.current === sentText) {
        draftRef.current = next.text
        setText(next.text)
        closeEditor()
      }
    }
    pendingWrite.current = true
    setSaving(true)
    try {
      accept(await api.replaceMcps(scope, servers, expected.servers, { silent: [409] }))
    } catch (error) {
      await confirmDocumentOverwrite({
        error,
        t,
        notification,
        confirmation,
        isCurrent,
        draftUnchanged: () => draftRef.current === sentText,
        fetchLatest: async () => {
          const next = snapshot(await api.listMcps(scope, { fresh: true }))
          latestRef.current = next
          return { content: next.text }
        },
        overwrite: async () => {
          accept(await api.replaceMcps(scope, servers, latestRef.current?.servers))
        }
      })
    } finally {
      pendingWrite.current = false
      if (activeScope.current === scope) setSaving(false)
    }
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
          <Button disabled={(!dirty && !unavailable) || saving || reloading}
            loading={reloading} onClick={reset}>
            {t.resources.jsonReload}
          </Button>
          <Button
            type="primary"
            loading={saving}
            disabled={baseline === null || !dirty || saving || reloading}
            onClick={save}
          >
            {t.resources.jsonSave}
          </Button>
        </>
      }
      destroyOnHidden
      width={720}
    >
      {unavailable ? (
        <div role="alert" className="mb-3 text-msa-text-2">
          {t.resources.jsonUnavailable}
        </div>
      ) : null}
      <div className="overflow-hidden rounded-xl border border-msa-line-1">
        <CodeEditor
          value={text}
          onChange={(next) => {
            confirmation.current?.destroy()
            draftRef.current = next
            setText(next)
          }}
          language="json"
          height={460}
        />
      </div>
    </Modal>
  )
}