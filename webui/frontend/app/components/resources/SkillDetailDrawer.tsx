import { Button, Drawer, Segmented, Select, Tooltip } from 'antd'
import type { TreeDataNode } from 'antd'
import { useEffect, useMemo, useRef, useState } from 'react'
import { CodeEditor } from '~/components/common/CodeEditor'
import { DeferredSkeleton } from '~/components/common/DeferredSkeleton'
import { FolderTree } from '~/components/common/FolderTree'
import { HtmlPreview } from '~/components/common/HtmlPreview'
import { Markdown } from '~/components/common/Markdown'
import { api } from '~/lib/api'
import { useT } from '~/lib/i18n'
import type { Skill, SkillPlan } from '~/lib/types'
import ViewIcon from '~/assets/icons/view.svg?react'
import TerminalIcon from '~/assets/icons/terminal.svg?react'
import { docKindFor, languageFor } from '~/lib/editorLanguage'
import { makeRefResolver } from '~/lib/previewRefs'
import { SkillUpdatePanel } from './SkillUpdatePanel'
import { SkillStatusTags } from './SkillCard'
import { SkillsFromLinkModal } from './SkillsFromLinkModal'

export type SkillManagementView = 'files' | 'update' | 'restore' | 'link'

interface Props {
  open: boolean
  skill: Skill | null
  /** Sibling skills shown in the top-left switcher dropdown. */
  allSkills: Skill[]
  onClose: () => void
  afterOpenChange?: (open: boolean) => void
  onSkillChange: (skill: Skill) => void
  onUpdated?: () => void
  initialView?: SkillManagementView
  initialPlan?: SkillPlan
}

type ViewMode = 'preview' | 'code'

/** Build a FolderTree data set from the backend's flat relative-path list.
 * Keys follow the FolderTree convention (`dir:<path>` / `file:<path>`) so the
 * tree infers icons itself. Directories first, then files, both sorted. */
function buildTree(paths: string[]): TreeDataNode[] {
  interface DirNode {
    dirs: Map<string, DirNode>
    files: string[] // full relative paths
  }
  const root: DirNode = { dirs: new Map(), files: [] }
  for (const p of paths) {
    const parts = p.split('/')
    let cur = root
    for (const part of parts.slice(0, -1)) {
      let next = cur.dirs.get(part)
      if (!next) {
        next = { dirs: new Map(), files: [] }
        cur.dirs.set(part, next)
      }
      cur = next
    }
    cur.files.push(p)
  }
  const toNodes = (node: DirNode, prefix: string): TreeDataNode[] => {
    const dirs = [...node.dirs.entries()]
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([name, child]) => {
        const full = prefix ? `${prefix}/${name}` : name
        return {
          key: `dir:${full}`,
          title: name,
          children: toNodes(child, full)
        } as TreeDataNode
      })
    const files = [...node.files]
      .sort((a, b) => a.localeCompare(b))
      .map(
        (p) =>
          ({
            key: `file:${p}`,
            title: p.split('/').pop() ?? p,
            isLeaf: true
          }) as TreeDataNode
      )
    return [...dirs, ...files]
  }
  return toNodes(root, '')
}

export function SkillDetailDrawer({
  open,
  skill: currentSkill,
  allSkills,
  onClose,
  afterOpenChange,
  onSkillChange,
  onUpdated,
  initialView = 'files',
  initialPlan
}: Props) {
  const { t } = useT()
  const [retained, setRetained] = useState({ skill: currentSkill, open })
  // Always render live data. Retain it only for the leave animation if the
  // selected skill disappears from the list; never use it to reopen a skill.
  if (
    open !== retained.open ||
    (currentSkill && currentSkill !== retained.skill)
  ) {
    setRetained({ skill: currentSkill ?? (open ? null : retained.skill), open })
  }
  const skill = currentSkill ?? (!open ? retained.skill : null)
  const [managementView, setManagementView] = useState<SkillManagementView>(
    initialView
  )
  const [linkOpen, setLinkOpen] = useState(false)
  const [linkPlan, setLinkPlan] = useState<SkillPlan | null>(initialPlan ?? null)
  useEffect(() => {
    setLinkOpen(false)
    if (!open || !currentSkill) return
    setLinkPlan(initialPlan ?? null)
    setManagementView(initialView)
  }, [open, skill?.id, initialView, initialPlan])
  const [selected, setSelected] = useState<string>('SKILL.md')
  const [viewMode, setViewMode] = useState<ViewMode>('preview')
  // Real relative paths of the skill's directory (from the backend).
  const [files, setFiles] = useState<string[]>(['SKILL.md'])
  // Fetched file bodies keyed by relative path; null ⇒ binary file.
  const [bodies, setBodies] = useState<Record<string, string | null>>({})
  const fetchSeq = useRef(0)

  useEffect(() => {
    if (!open || !skill) return
    setSelected('SKILL.md')
    setViewMode('preview')
    // Start with NO cached bodies. This used to seed
    // `bodies['SKILL.md'] = skill.content` as an "instant first paint", but
    // `content` on a discovered skill is its DESCRIPTION, not the file (see
    // backends/ms_agent/skills.py `_discovered_to_schema`) — so the pane showed a
    // single paragraph where the real document belongs. Worse, the lazy loader
    // below bails on `selected in bodies`, so the seed also SUPPRESSED the fetch
    // that would have corrected it: the first open only looked right by racing
    // (its effect still saw an empty `bodies` closure and fetched), while every
    // reopen re-seeded and stuck at the description.
    setBodies({})
    setFiles(['SKILL.md'])
    const seq = ++fetchSeq.current
    api
      .listSkillFiles(skill.id)
      .then((rows) => {
        if (seq !== fetchSeq.current) return
        if (rows.length) setFiles(rows.map((r) => r.path))
      })
      // Swallowed on purpose: `files` keeps its ['SKILL.md'] default, which is
      // a usable tree. Nothing is gated on this request resolving.
      .catch(() => {})
  }, [open, skill?.id, skill?.installation?.updated_at])

  // Lazy-load the selected file's content (cached per path).
  useEffect(() => {
    if (!open || !skill) return
    if (selected in bodies) return
    const seq = fetchSeq.current
    api
      .getSkillFile(skill.id, selected)
      .then((f) => {
        if (seq !== fetchSeq.current) return
        setBodies((prev) => ({ ...prev, [f.path]: f.content }))
      })
      .catch(() => {
        if (seq !== fetchSeq.current) return
        // Must record the path as fetched. `isLoading` below is
        // `!(selected in bodies)`, so bailing without writing anything leaves
        // the pane on its skeleton permanently — `''` renders as an empty file,
        // and the toast `api.ts` raises is what says the read failed.
        setBodies((prev) => ({ ...prev, [selected]: '' }))
      })
  }, [open, skill, selected, bodies])

  const treeData = useMemo(() => buildTree(files), [files])
  const body = skill ? bodies[selected] : undefined

  const language = languageFor(selected)
  const docKind = docKindFor(selected)
  const isBinary = body === null
  // Relative references in a skill document point at the skill's own files.
  const previewRefs = useMemo(
    () =>
      skill
        ? makeRefResolver(selected, (path) =>
            api.skillFileRawUrl(skill.id, path)
          )
        : undefined,
    [skill, selected]
  )
  // `undefined` = not fetched yet; `null` = binary; `''` = a genuinely empty
  // file. Only the first deserves a loading state — without this the pane
  // rendered an empty document while the request was in flight.
  const isLoading = skill != null && !(selected in bodies)
  const canUpdate = !!skill?.capabilities?.can_update &&
    skill.update?.remote_status === 'available'
  const view = managementView === 'update' && !canUpdate ? 'files' : managementView

  return (
    <Drawer
      open={open}
      onClose={onClose}
      afterOpenChange={(visible) => {
        if (!visible) {
          setRetained((current) =>
            current === retained && !current.open
              ? { ...current, skill: null }
              : current
          )
        }
        afterOpenChange?.(visible)
      }}
      placement="right"
      drawerRender={(panel) => (
        <div className="contents" inert={!open}>
          {panel}
        </div>
      )}
      size="min(1100px, 100vw)"
      title={skill ? (
        <div className="grid w-full min-w-0 grid-cols-[minmax(0,1fr)_auto] items-center gap-2 sm:grid-cols-[minmax(0,1fr)_auto_minmax(0,1fr)]">
          <div className="col-start-1 row-start-1 flex min-w-0 flex-wrap items-center gap-2">
            {allSkills.length > 1 && view !== 'link' ? (
              <Select
                value={skill.id}
                aria-label={t.skillDetail.title}
                onChange={(id) => {
                  if (!open || !currentSkill) return
                  const next = allSkills.find((s) => s.id === id)
                  if (next) onSkillChange(next)
                }}
                options={allSkills.map((s) => ({ value: s.id, label: s.name }))}
                className="w-48 max-w-full"
                showSearch={{ optionFilterProp: 'label' }}
              />
            ) : (
              <span className="block truncate">{skill.name}</span>
            )}
            {skill.installation && view !== 'link' && (
              <span className="shrink-0 rounded-md bg-msa-fill-2 px-2 py-1 text-xs font-normal text-msa-text-3">
                {t.skillManagement.linkedSource}
              </span>
            )}
            {view !== 'link' && <SkillStatusTags skill={skill} />}
          </div>
          {canUpdate && view !== 'link' && (
            <Segmented<'files' | 'update'>
              className="col-span-2 row-start-2 justify-self-center sm:col-span-1 sm:col-start-2 sm:row-start-1"
              value={view === 'update' ? 'update' : 'files'}
              options={[
                { value: 'files', label: t.skillManagement.detailsTab },
                { value: 'update', label: t.skillManagement.updateContent }
              ]}
              onChange={(view) => {
                setLinkPlan(null)
                setManagementView(view)
              }}
            />
          )}
          <div className="col-start-2 row-start-1 flex flex-wrap justify-end gap-2 sm:col-start-3">
            {view === 'link' ? (
              <Button type="text" onClick={() => setLinkOpen(true)}>
                {t.skillManagement.editSource}
              </Button>
            ) : (
              <>
                {skill.capabilities?.can_link && (
                  <Button onClick={() => setLinkOpen(true)}>
                    {skill.installation ? t.skillManagement.sourceDetails : t.skillManagement.linkSource}
                  </Button>
                )}
                {skill.capabilities?.can_restore && (
                  <Button
                    disabled={!open || view === 'restore'}
                    onClick={() => setManagementView('restore')}
                  >
                    {t.skillManagement.restore}
                  </Button>
                )}
              </>
            )}
          </div>
        </div>
      ) : t.skillDetail.title}
      styles={{ body: { padding: 0 } }}
    >
      {!skill ? null : view !== 'files' ? (
        <SkillUpdatePanel
          key={`${skill.id}:${view}`}
          skill={skill}
          kind={view}
          initialPlan={linkPlan}
          onRelink={() => setLinkOpen(true)}
          onCancel={view === 'link' ? onClose : () => setManagementView('files')}
          onApplied={() => {
            setBodies({})
            setManagementView('files')
            onUpdated?.()
            if (view === 'link') onClose()
          }}
        />
      ) : (
        <div className="flex h-full">
          <aside className="hidden w-60 shrink-0 flex-col border-r border-msa-line-1 lg:flex">
            <div className="min-h-0 flex-1 overflow-auto p-2">
              <FolderTree
                treeData={treeData}
                selectedKey={`file:${selected}`}
                onSelect={(key) => {
                  if (!key.startsWith('file:')) return
                  setSelected(key.slice('file:'.length))
                  setViewMode('preview')
                }}
              />
            </div>
          </aside>

          <section className="flex min-w-0 flex-1 flex-col">
            <header className="flex shrink-0 items-center gap-1 border-b border-msa-line-1 px-3 py-2">
              <span className="truncate text-sm font-medium text-msa-text-1">
                {selected}
              </span>
              <span className="flex-1" />
              {docKind && !isBinary && (
                <Segmented<ViewMode>
                  size="small"
                  value={viewMode}
                  onChange={setViewMode}
                  options={[
                    {
                      value: 'preview',
                      icon: (
                        <Tooltip title={t.common.viewPreview}>
                          <ViewIcon className="h-5 w-5" />
                        </Tooltip>
                      )
                    },
                    {
                      value: 'code',
                      icon: (
                        <Tooltip title={t.common.viewCode}>
                          <TerminalIcon className="h-5 w-5" />
                        </Tooltip>
                      )
                    }
                  ]}
                />
              )}
            </header>
            <div className="min-h-0 flex-1 flex flex-col">
              {isLoading ? (
                <DeferredSkeleton rows={8} className="px-4 py-4" />
              ) : isBinary ? (
                <div className="flex h-full items-center justify-center text-sm text-msa-text-3">
                  {t.skillDetail.binaryFile}
                </div>
              ) : docKind === 'markdown' && viewMode === 'preview' ? (
                <div className="px-4 py-4 h-full overflow-auto">
                  <Markdown
                    content={body ?? ''}
                    frontmatter
                    resolveRef={previewRefs}
                  />
                </div>
              ) : docKind === 'html' && viewMode === 'preview' ? (
                <HtmlPreview
                  src={api.skillFileRawUrl(skill.id, selected)}
                  title={selected}
                />
              ) : (
                <div className="py-4 h-full">
                  <CodeEditor
                    value={body ?? ''}
                    language={language}
                    height="100%"
                    readOnly
                    fullFeatures
                  />
                </div>
              )}
            </div>
          </section>
        </div>
      )}
      {skill && (
        <SkillsFromLinkModal
          open={open && !!currentSkill && linkOpen}
          scope={skill.scope}
          linkSkill={skill}
          initialSource={view === 'link' ? linkPlan?.items[0]?.source?.url ?? '' : undefined}
          onClose={() => setLinkOpen(false)}
          onImported={() => {}}
          onPrepared={(plan) => {
            setLinkPlan(plan)
            setLinkOpen(false)
            setManagementView('link')
          }}
        />
      )}
    </Drawer>
  )
}
