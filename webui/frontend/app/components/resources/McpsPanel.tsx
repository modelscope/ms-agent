import { App, Button, Pagination } from 'antd'
import { useEffect, useRef, useState } from 'react'
import { useSearchParams } from 'react-router'
import { CardSkeletonGrid } from '~/components/common/CardSkeletonGrid'
import { EmptyState, EmptyStateAction } from '~/components/common/EmptyState'
import { api } from '~/lib/api'
import { useMcps } from '~/lib/resources'
import { useT } from '~/lib/i18n'
import { useMcpHealth } from '~/lib/mcpHealth'
import type { Mcp, Scope } from '~/lib/types'
import { McpCard } from './McpCard'
import { McpCustomModal } from './McpCustomModal'
import { McpJsonModal } from './McpJsonModal'

type ImportSource = 'custom' | null

interface McpsPanelProps {
  viaJson?: boolean
  onViaJsonChange?: (v: boolean) => void
  importing?: ImportSource
  onImportingChange?: (v: ImportSource) => void
}

export function McpsPanel({
  viaJson = false,
  onViaJsonChange,
  importing: importingProp,
  onImportingChange
}: McpsPanelProps) {
  const { t } = useT()
  const { message } = App.useApp()
  const [searchParams] = useSearchParams()
  // Scope lives in the URL (?scope=), so it is derived, not mirrored in state.
  const activeScope: Scope =
    (searchParams.get('scope') as Scope | null) ?? 'global'
  const { items, failed, refreshing, refresh } = useMcps(activeScope)
  const retry = () => { void refresh().catch(() => {}) }
  const [editingMcp, setEditingMcp] = useState<Mcp | null>(null)
  const [importingInternal, setImportingInternal] = useState<ImportSource>(null)
  const [page, setPage] = useState(1)

  const PAGE_SIZE = 12
  const currentPage = Math.min(page, Math.max(1, Math.ceil((items?.length ?? 0) / PAGE_SIZE)))

  const importing = importingProp ?? importingInternal
  const setImporting = onImportingChange ?? setImportingInternal

  // Reachability, by mcp id. Resolved alongside the list so a stale endpoint is
  // visible without the user having to test each card by hand — that manual
  // probe is still there, it just is not the only way to find out any more.
  // Shared with the project tab and the composer pill through `useMcpHealth`,
  // which serves the last sweep from memory: coming back to this page used to
  // re-probe every server (seconds, with all the cards spinning) even though
  // the answer was already known. Stale-while-revalidate is part of that
  // contract — known verdicts stay on screen while a sweep re-runs, so only
  // cards with no verdict yet spin, gated by `sweeping`.
  const {
    rows: health,
    sweeping,
    check: checkHealth
  } = useMcpHealth()

  // A JUST-ADDED stdio server gets one deep check (real spawn+initialize):
  // the sweep's existence-only probe would light it green while the package
  // is broken or still cold-installing — observed with a server that crashes
  // against a newer mcp SDK and looked fine until a chat needed it.
  const [deepChecking, setDeepChecking] = useState<Set<string>>(new Set())
  const knownIdsRef = useRef<Set<string> | null>(null)
  const deepCheck = (id: string) => {
    setDeepChecking((prev) => new Set(prev).add(id))
    checkHealth(id)
      .catch(() => {})
      .finally(() =>
        setDeepChecking((prev) => {
          const next = new Set(prev)
          next.delete(id)
          return next
        })
      )
  }

  useEffect(() => {
    setPage(1)
    knownIdsRef.current = null
  }, [activeScope])
  useEffect(() => {
    if (!items) return
    const known = knownIdsRef.current
    knownIdsRef.current = new Set(items.map((row) => row.id))
    if (known)
      items
        .filter((row) => row.enabled && row.transport === 'stdio' && !known.has(row.id))
        .forEach((row) => deepCheck(row.id))
  }, [items])

  const scopeBadge =
    activeScope === 'global'
      ? t.mcpImport.hubGlobalBadge
      : t.mcpImport.hubProjectBadge

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="min-h-0 flex-1 overflow-auto">
        {failed && items !== null && items.length > 0 && (
          <div role="alert" className="mb-4 flex items-center justify-between gap-2 text-sm text-msa-text-2">
            <span>{t.errors.requestFailed}</span>
            <Button size="small" loading={refreshing} onClick={retry}>
              {t.skillManagement.retry}
            </Button>
          </div>
        )}
        {failed && (items === null || items.length === 0) ? (
          <div role="alert">
            <EmptyState
              size="lg"
              description={t.errors.requestFailed}
              action={
                <EmptyStateAction loading={refreshing} onClick={retry}>
                  {t.skillManagement.retry}
                </EmptyStateAction>
              }
            />
          </div>
        ) : items === null ? (
          <CardSkeletonGrid />
        ) : items.length === 0 ? (
          <EmptyState
            size="lg"
            description={`${t.resources.mcpEmpty}${t.resources.mcpEmptyHint}`}
            action={
              <EmptyStateAction onClick={() => setImporting('custom')}>
                {t.resources.addNow}
              </EmptyStateAction>
            }
          />
        ) : (
          <>
            <div className="grid gap-3 grid-cols-1 sm:grid-cols-2 lg:grid-cols-3">
              {items
                .slice((currentPage - 1) * PAGE_SIZE, currentPage * PAGE_SIZE)
                .map((m) => (
                  <McpCard
                    key={m.id}
                    mcp={m}
                    probing={
                      (sweeping && !health[m.id]) || deepChecking.has(m.id)
                    }
                    healthy={
                      deepChecking.has(m.id)
                        ? undefined // the shallow verdict must not flash green
                        : health[m.id]?.healthy
                    }
                    healthError={
                      deepChecking.has(m.id) ? undefined : health[m.id]?.error
                    }
                    onToggle={async (v) => {
                      await api.updateMcp(m.id, { enabled: v })
                    }}
                    onReconnect={async () => {
                      try {
                        await api.reconnectMcp(m.id)
                        message.success(t.resources.reconnectScheduled)
                      } catch {
                        message.error(t.resources.statusError)
                      }
                    }}
                    onTest={async () => {
                      try {
                        const result = await checkHealth(m.id)
                        if (result.healthy) {
                          message.success(`${m.name}: ${t.resources.statusOk}`)
                        } else {
                          message.error(`${m.name}: ${result.error || t.resources.statusError}`)
                        }
                      } catch {
                        message.error(`${m.name}: ${t.resources.statusError}`)
                      }
                    }}
                    onEdit={() => setEditingMcp(m)}
                    onRemove={async () => {
                      await api.deleteMcp(m.id)
                    }}
                  />
                ))}
            </div>
            {items.length > PAGE_SIZE && (
              <div className="mt-4 flex justify-end">
                <Pagination
                  current={currentPage}
                  pageSize={PAGE_SIZE}
                  total={items.length}
                  onChange={setPage}
                  size="small"
                />
              </div>
            )}
          </>
        )}
      </div>

      <McpJsonModal
        open={viaJson}
        scope={activeScope}
        scopeBadge={scopeBadge}
        items={failed ? null : items}
        onSaved={() => onViaJsonChange?.(false)}
        onClose={() => onViaJsonChange?.(false)}
      />

      <McpCustomModal
        open={importing === 'custom' || !!editingMcp}
        scope={activeScope}
        editingMcp={editingMcp}
        scopeBadge={scopeBadge}
        onClose={() => {
          setImporting(null)
          setEditingMcp(null)
        }}
        onSaved={() => {
          setImporting(null)
          setEditingMcp(null)
        }}
      />
    </div>
  )
}
