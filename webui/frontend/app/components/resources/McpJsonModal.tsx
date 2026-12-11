import { App, Button, Modal } from 'antd'
import { useLayoutEffect, useMemo, useRef, useState } from 'react'
import { CodeEditor } from '~/components/common/CodeEditor'
import { api } from '~/lib/api'
import { useT } from '~/lib/i18n'
import type { Mcp, Scope } from '~/lib/types'
import { fromMcpServers, toMcpServers } from './mcpJson'
import { ScopeBadge } from './ScopeBadge'

interface McpJsonModalProps {
  open: boolean
  scope: Scope
  scopeBadge?: string
  items: Mcp[] | null
  onSaved: () => void
  onClose: () => void
}

/**
 * Edits a whole scope's MCP servers as one `mcp.json` document, in a dialog.
 *
 * It used to replace the card list in place, which meant the list — the thing
 * the document is a view OF — was gone while editing it, and the surrounding
 * toolbar had to be disabled by hand to keep the two editing paths apart. A
 * modal gets both for free: the cards stay visible behind it, and its mask is
 * what stops anyone from adding a server underneath a pending document.
 */
export function McpJsonModal({
  open,
  scope,
  scopeBadge,
  items,
  onSaved,
  onClose
}: McpJsonModalProps) {
  const { t } = useT()
  const { message } = App.useApp()
  const original = useMemo(
    () => items === null ? '' : JSON.stringify(toMcpServers(items), null, 2),
    [items]
  )
  const [text, setText] = useState(original)
  const [baseline, setBaseline] = useState(original)
  const [saving, setSaving] = useState(false)
  const draftRef = useRef(original)
  const baselineRef = useRef(original)
  const activeScope = useRef(scope)
  const editorOpen = useRef(false)
  const editRevision = useRef(0)
  const pendingWrites = useRef(new Set<Scope>())

  useLayoutEffect(() => {
    const changedScope = activeScope.current !== scope
    const reopened = open && !editorOpen.current
    if (changedScope || reopened || open !== editorOpen.current) editRevision.current++
    activeScope.current = scope
    editorOpen.current = open
    // External refreshes advance clean drafts only. A real reopen/scope change
    // discards the previous editor's abandoned draft, even with identical items.
    if (changedScope || reopened || (open && draftRef.current === baselineRef.current)) {
      draftRef.current = original
      setText(original)
    }
    baselineRef.current = original
    setBaseline(original)
    setSaving(pendingWrites.current.has(scope))
  }, [open, scope, original])

  useLayoutEffect(() => () => {
    editorOpen.current = false
    editRevision.current++
  }, [])

  const changeDraft = (next: string) => {
    if (next !== draftRef.current) editRevision.current++
    draftRef.current = next
    setText(next)
  }

  const closeEditor = () => {
    editorOpen.current = false
    editRevision.current++
    onClose()
  }

  const dirty = text !== baseline

  const save = async () => {
    if (items === null || !editorOpen.current || activeScope.current !== scope || pendingWrites.current.has(scope)) return
    const revision = editRevision.current
    let parsed
    try {
      parsed = fromMcpServers(text)
    } catch (e) {
      message.error(`${t.resources.jsonInvalid} (${(e as Error).message})`)
      return
    }
    pendingWrites.current.add(scope)
    setSaving(true)
    try {
      // ONE atomic call. Deleting every server and re-creating them from the
      // document (what this did before) meant a rename left the old server
      // behind whenever its delete was lost to a concurrent one, and a single
      // rejected entry wiped the whole scope, since the deletes had landed.
      const saved = await api.replaceMcps(
        scope,
        parsed.map((m) => ({ ...m, scope }))
      )
      if (activeScope.current !== scope) return
      const stored = JSON.stringify(toMcpServers(saved), null, 2)
      baselineRef.current = stored
      setBaseline(stored)
      // Both callbacks may dismiss the modal. Never call either for a newer
      // draft, a reopened editor, or another scope; the API already refreshes.
      if (editorOpen.current && editRevision.current === revision) {
        onSaved()
        if (activeScope.current === scope && editorOpen.current && editRevision.current === revision) {
          closeEditor()
        }
      }
    } catch {
      // The API reports failures; retain the draft for retry.
    } finally {
      pendingWrites.current.delete(scope)
      if (activeScope.current === scope) setSaving(false)
    }
  }

  return (
    <Modal
      open={open}
      onCancel={closeEditor}
      // Saving replaces every server in ONE scope, so the title says which —
      // same badge the add/edit dialog carries.
      title={
        <div className="flex items-center gap-2">
          <span>{t.resources.viaJson}</span>
          <ScopeBadge>{scopeBadge}</ScopeBadge>
        </div>
      }
      // The three buttons this view has always had, now the dialog's footer.
      footer={
        <>
          <Button onClick={closeEditor}>{t.resources.cancel}</Button>
          <Button disabled={!dirty} onClick={() => changeDraft(baseline)}>
            {t.resources.jsonReset}
          </Button>
          <Button
            type="primary"
            loading={saving}
            disabled={items === null || !dirty || saving}
            onClick={save}
          >
            {t.resources.jsonSave}
          </Button>
        </>
      }
      // Unmounts monaco with the dialog instead of keeping an editor alive for
      // every scope the user has ever opened.
      destroyOnHidden
      width={720}
    >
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
