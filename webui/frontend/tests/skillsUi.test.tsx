import { beforeEach, expect, it, vi } from 'vitest'
import { isValidElement, type ReactElement, type ReactNode } from 'react'
import type { Scope, Skill, SkillPlan, SkillSource, SkillSourcePreview } from '~/lib/types'
import en from '~/lib/locales/en.json'

const state = vi.hoisted(() => ({ values: [] as unknown[], cursor: 0, skills: [] as Skill[],
  effects: [] as (() => unknown)[], info: vi.fn(), error: vi.fn() }))
vi.mock('react', async importOriginal => ({
  ...await importOriginal<typeof import('react')>(),
  useState: (initial: unknown) => {
    const index = state.cursor++
    if (!(index in state.values)) state.values[index] = initial
    return [state.values[index], (next: unknown) => {
      state.values[index] = typeof next === 'function' ? next(state.values[index]) : next
    }]
  },
  useRef: (initial: unknown) => {
    const index = state.cursor++
    if (!(index in state.values)) state.values[index] = { current: initial }
    return state.values[index]
  },
  useCallback: (callback: unknown) => callback,
  useMemo: (factory: () => unknown) => factory(), useEffect: (effect: () => unknown) => { state.effects.push(effect) }
}))
vi.mock('antd', () => ({ Alert: 'alert', Button: 'button', Checkbox: 'checkbox', Dropdown: 'dropdown',
  Pagination: 'pagination', Popconfirm: 'popconfirm', Input: 'input', Modal: 'modal',
  Radio: 'radio', Select: 'select', Tooltip: 'tooltip', Drawer: 'drawer', Segmented: 'segmented', Spin: 'spin',
  App: { useApp: () => ({ message: { info: state.info, error: state.error, success: vi.fn() } }) } }))
vi.mock('~/lib/i18n', () => ({ useT: () => ({ t: en }) }))
vi.mock('~/lib/resources', () => ({ useSkills: () => ({ items: state.skills }),
  useSkillSettings: () => ({ items: { auto_check: true } }) }))
vi.mock('~/lib/skillManagement', async importOriginal => ({
  ...await importOriginal<typeof import('~/lib/skillManagement')>(),
  useSkillOperation: () => ({ run: async (launch: () => Promise<{ result: unknown }>) => (await launch()).result, cancel: vi.fn() })
}))
vi.mock('~/lib/api', async importOriginal => {
  const actual = await importOriginal<typeof import('~/lib/api')>()
  return { ...actual, notifyApiChange: vi.fn(), api: { ...actual.api,
    checkSkillUpdates: vi.fn(), setSkillManagementSettings: vi.fn(),
    inspectSkillSource: vi.fn(), prepareSkillInstall: vi.fn(), prepareSkillLink: vi.fn(), applySkillPlan: vi.fn(),
    prepareSkillUpdate: vi.fn(), skillPlanDiff: vi.fn() } }
})
vi.mock('~/components/common/CardSkeletonGrid', () => ({ CardSkeletonGrid: 'skeleton' }))
vi.mock('~/components/common/DeferredSkeleton', () => ({ DeferredSkeleton: 'deferred-skeleton' }))
vi.mock('~/components/common/EmptyState', () => ({ EmptyState: 'empty', EmptyStateAction: 'action' }))
vi.mock('~/components/common/MsaSwitch', () => ({ MsaSwitch: 'switch' }))
vi.mock('~/components/common/MsaButton', () => ({ MsaButton: 'msa-button' }))
vi.mock('~/components/common/CodeEditor', () => ({ CodeEditor: 'code-editor' }))
vi.mock('~/components/common/FolderTree', () => ({ FolderTree: 'folder-tree' }))
vi.mock('~/components/common/HtmlPreview', () => ({ HtmlPreview: 'html-preview' }))
vi.mock('~/components/common/Markdown', () => ({ Markdown: 'markdown' }))
vi.mock('~/components/resources/SkillUpdatePanel', () => ({ SkillUpdatePanel: 'update-panel' }))
vi.mock('~/assets/icons/more.svg?react', () => ({ default: 'more' }))
vi.mock('~/assets/icons/arrow-down.svg?react', () => ({ default: 'arrow-down' }))
vi.mock('~/assets/icons/link.svg?react', () => ({ default: 'link' }))
vi.mock('~/assets/icons/add.svg?react', () => ({ default: 'add' }))
vi.mock('~/assets/icons/plus-minus.svg?react', () => ({ default: 'plus-minus' }))
vi.mock('~/assets/icons/minus.svg?react', () => ({ default: 'minus' }))
vi.mock('~/components/resources/SkillDetailDrawer', () => ({ SkillDetailDrawer: 'detail' }))
vi.mock('~/components/resources/SkillsFromLinkModal', () => ({ SkillsFromLinkModal: 'link-modal' }))
vi.mock('~/components/resources/SkillsFromLocalModal', () => ({ SkillsFromLocalModal: 'local-modal' }))

import { SkillCollection, SkillUpdateMenu } from '~/components/resources/SkillCollection'
import { SkillCard, SkillStatusTags } from '~/components/resources/SkillCard'
import { SkillSourceDetails } from '~/components/resources/SkillSourceDetails'
import { AnimatedHeight } from '~/components/common/AnimatedHeight'
import { api, notifyApiChange } from '~/lib/api'
const { SkillsFromLinkModal } = await vi.importActual<typeof import('~/components/resources/SkillsFromLinkModal')>(
  '~/components/resources/SkillsFromLinkModal')
const { SkillDetailDrawer } = await vi.importActual<typeof import('~/components/resources/SkillDetailDrawer')>(
  '~/components/resources/SkillDetailDrawer')
const { SkillUpdatePanel } = await vi.importActual<typeof import('~/components/resources/SkillUpdatePanel')>(
  '~/components/resources/SkillUpdatePanel')

const skill = (id: string, available = false): Skill => ({ id, name: id, scope: 'global', kind: 'bundle',
  content: id, enabled: true, created_at: '', origin: 'managed', removable: true,
  update: { remote_status: available ? 'available' : 'current', local_status: 'clean' },
  capabilities: { can_check: true, can_update: available, can_link: !available, can_restore: available } })
function elements(node: ReactNode): ReactElement<any>[] {
  if (Array.isArray(node)) return node.flatMap(elements)
  if (!isValidElement<{ children?: ReactNode }>(node)) return []
  return [node, ...elements(node.props.children)]
}
function collection() {
  state.cursor = 0
  return elements(SkillCollection({ scope: 'global', importing: null, onImportingChange: vi.fn() }))
}
const cards = () => collection().filter(node => node.type === SkillCard)
beforeEach(() => { state.values = []; state.effects = []; state.cursor = 0; state.skills = []; vi.clearAllMocks() })

it('offers both empty-state import choices on hover', () => {
  const onImportingChange = vi.fn()
  const empty = elements(SkillCollection({ scope: 'global', importing: null, onImportingChange }))
    .find(node => node.type === 'empty')!
  const dropdown = empty.props.action
  expect(dropdown.props.trigger).toEqual(['hover'])
  dropdown.props.menu.items.forEach((item: { onClick: () => void }) => item.onClick())
  expect(onImportingChange.mock.calls).toEqual([['link'], ['local']])
})

it('shows an update notice and puts all available skills before current ones without mutating the resource list', () => {
  state.skills = [skill('current-a'), skill('update-a', true), skill('current-b'), skill('update-b', true)]
  state.skills[0].update!.local_status = 'modified'
  expect(cards().map(card => card.props.skill.id)).toEqual(['update-a', 'update-b', 'current-a', 'current-b'])
  expect(state.skills.map(item => item.id)).toEqual(['current-a', 'update-a', 'current-b', 'update-b'])
  expect(collection().find(node => node.type === 'alert')?.props.title).toContain('2 skills')
  expect(collection().some(node => node.type === 'segmented')).toBe(false)
})

it('dismisses the notice without hiding cards and shows it again for a different available set of the same size', () => {
  state.skills = [skill('first', true), skill('second')]
  collection().find(node => node.type === 'alert')!.props.onClose()
  expect(collection().some(node => node.type === 'alert')).toBe(false)
  expect(cards()).toHaveLength(2)
  state.skills = [skill('first'), skill('second', true)]
  expect(collection().some(node => node.type === 'alert')).toBe(true)
})

it.each([['onView', 'files'], ['onUpdate', 'update'], ['onRestore', 'restore']])(
  '%s opens the selected skill in the %s view', (action, view) => {
    state.skills = [skill('selected', true)]
    cards()[0].props[action]()
    const detail = collection().find(node => node.type === 'detail')!
    expect(detail.props.open).toBe(true)
    expect(detail.props.skill.id).toBe('selected')
    expect(detail.props.initialView).toBe(view)
  }
)

it.each(['managed', 'standard', 'legacy-path', 'external', 'content'] as const)(
  'opens source linking for origin=%s without details, then passes the prepared plan into the drawer', origin => {
  state.skills = [{ ...skill('selected'), origin }]
  cards()[0].props.onLink()
  expect(collection().find(node => node.type === 'detail')!.props.open).toBe(false)
  const modal = collection().find(node => node.type === 'link-modal')!
  expect(modal.props).toMatchObject({ open: true, linkSkill: state.skills[0] })
  modal.props.onClose()
  expect(collection().find(node => node.type === 'link-modal')!.props.open).toBe(false)
  expect(collection().find(node => node.type === 'detail')!.props.open).toBe(false)
  cards()[0].props.onLink()
  const plan = { id: 'replacement', kind: 'link' as const, items: [], expires_at: '' }
  collection().find(node => node.type === 'link-modal')!.props.onPrepared(plan)
  expect(collection().find(node => node.type === 'link-modal')!.props.open).toBe(false)
  expect(collection().find(node => node.type === 'detail')!.props)
    .toMatchObject({ open: true, initialView: 'link', initialPlan: plan })
  state.values = []; state.cursor = 0
  const onClose = vi.fn()
  const drawer = SkillDetailDrawer({ open: true, skill: state.skills[0], allSkills: state.skills,
    initialView: 'link', initialPlan: plan, onClose, onSkillChange: vi.fn() })
  expect(elements(drawer).find(node => node.type === 'link-modal')!.props.open).toBe(false)
  const confirmation = elements(drawer).find(node => node.type === 'update-panel')!
  expect(confirmation.props).toMatchObject({ kind: 'link', initialPlan: plan })
  confirmation.props.onCancel()
  expect(onClose).toHaveBeenCalledOnce()
  confirmation.props.onApplied()
  expect(onClose).toHaveBeenCalledTimes(2)
})

it.each(['available', 'unchecked', 'current', 'pinned', 'failed'] as const)(
  'shows the management tabs only for a confirmed available update (status=%s)', status => {
  const available = status === 'available'
  const selected = { ...skill('selected', available), update: { remote_status: status, local_status: 'modified' as const },
    capabilities: { can_update: true, can_link: true } }
  const render = () => {
    state.cursor = 0
    return SkillDetailDrawer({ open: true, skill: selected, allSkills: [selected], initialView: 'update',
      onClose: vi.fn(), onSkillChange: vi.fn() })
  }
  const nodes = elements(render().props.title)
  const statuses = nodes.find(node => node.type === SkillStatusTags)!
  expect(statuses.props.skill).toBe(selected)
  expect(elements(SkillStatusTags(statuses.props)).filter(node => node.type === 'span' && Array.isArray(node.props.children))
    .map(node => node.props.children[1])).toEqual([
      ...(available ? [en.skillManagement.available] : status === 'failed' ? [en.skillManagement.checkFailed] : []),
      en.skillManagement.modified
    ])
  const tabs = nodes.find(node => node.type === 'segmented')
  expect(!!tabs).toBe(available)
  if (tabs) expect(tabs.props.options.map((option: { value: string }) => option.value)).toEqual(['files', 'update'])
  expect(elements(render()).some(node => node.type === 'update-panel')).toBe(available)
  expect(elements(render()).some(node => node.type === 'folder-tree')).toBe(!available)
  expect(nodes.some(node => node.type === 'button' && node.props.children === en.skillManagement.restore)).toBe(false)
  expect(nodes.some(node => node.type === 'button' && node.props.children === en.skillManagement.linkSource)).toBe(true)
  if (tabs) {
    tabs.props.onChange('files')
    expect(elements(render()).some(node => node.type === 'folder-tree')).toBe(true)
    tabs.props.onChange('update')
    expect(elements(render()).find(node => node.type === 'update-panel')!.props.kind).toBe('update')
  }
})

it('opens source replacement from a tracked skill and shows the prepared diff before applying', () => {
  const selected: Skill = { ...skill('tracked', true), capabilities: { can_update: true, can_link: true },
    installation: { id: 'installation', source: { provider: 'github', repository: 'fixture/skills',
      ref: 'main', revision: 'a', selector_kind: 'branch', subdir: '', url: '' } } }
  const render = () => {
    state.cursor = 0
    return SkillDetailDrawer({ open: true, skill: selected, allSkills: [selected],
      onClose: vi.fn(), onSkillChange: vi.fn() })
  }
  const header = elements(render().props.title)
  expect(header.some(node => node.props.children === en.skillManagement.linkedSource)).toBe(true)
  expect(elements(render()).some(node => node.type === SkillSourceDetails)).toBe(false)
  header.find(node => node.type === 'button' && node.props.children === en.skillManagement.sourceDetails)!.props.onClick()
  const modal = elements(render()).find(node => node.type === 'link-modal')!
  expect(modal.props.open).toBe(true)
  expect(modal.props.linkSkill).toBe(selected)
  const sourceUrl = 'https://modelscope.cn/skills/replacement/skills/tree/master'
  const plan: SkillPlan = { id: 'replacement', kind: 'link', expires_at: '', items: [{ id: 'item', name: selected.name,
    runtime_skill_id: selected.id, local_status: 'clean', changes: [], source: { ...selected.installation!.source, url: sourceUrl } }] }
  modal.props.onPrepared(plan)
  expect(elements(render()).find(node => node.type === 'link-modal')!.props.open).toBe(false)
  expect(elements(render()).find(node => node.type === 'update-panel')!.props).toMatchObject({ kind: 'link', initialPlan: plan })
  const title = elements(render().props.title)
  expect(title.some(node => node.type === 'segmented')).toBe(false)
  expect(title.some(node => node.type === 'button' && node.props.children === en.skillManagement.linkSource)).toBe(false)
  expect(title.some(node => node.type === 'button' && node.props.children === en.skillManagement.files)).toBe(false)
  const edit = title.find(node => node.type === 'button' && node.props.children === en.skillManagement.editSource)!
  edit.props.onClick()
  const editing = elements(render()).find(node => node.type === 'link-modal')!
  expect(editing.props).toMatchObject({ open: true, initialSource: sourceUrl })
  editing.props.onClose()
  expect(elements(render()).find(node => node.type === 'link-modal')!.props.open).toBe(false)
  expect(elements(render()).find(node => node.type === 'update-panel')!.props.initialPlan).toBe(plan)
  edit.props.onClick()
  const revised = { ...plan, id: 'revised' }
  elements(render()).find(node => node.type === 'link-modal')!.props.onPrepared(revised)
  expect(elements(render()).find(node => node.type === 'update-panel')!.props.initialPlan).toBe(revised)
})

it('keeps restore available without update tabs', () => {
  const selected = { ...skill('restorable'), capabilities: { can_update: false, can_restore: true } }
  const render = () => {
    state.cursor = 0
    return SkillDetailDrawer({ open: true, skill: selected, allSkills: [selected],
      onClose: vi.fn(), onSkillChange: vi.fn() })
  }
  const restore = () => elements(render().props.title).find(node => node.type === 'button' && node.props.children === en.skillManagement.restore)!
  expect(restore().props.disabled).toBe(false)
  restore().props.onClick()
  const panel = elements(render()).find(node => node.type === 'update-panel')!
  expect(panel.props.kind).toBe('restore')
  expect(restore().props.disabled).toBe(true)
  expect(elements(render().props.title).some(node => node.type === 'segmented')).toBe(false)
  panel.props.onCancel()
  expect(restore().props.disabled).toBe(false)
  restore().props.onClick()
  elements(render()).find(node => node.type === 'update-panel')!.props.onApplied()
  expect(restore().props.disabled).toBe(false)
})

it.each([true, false])('marks available=%s on the card and gates source and restore menu items', available => {
  const onUpdate = vi.fn()
  const nodes = elements(SkillCard({ skill: skill('card', available), onToggle: vi.fn(),
    onView: vi.fn(), onUpdate, onLink: vi.fn(), onRestore: vi.fn(), onRemove: vi.fn() }))
  const update = nodes.find(node => node.type === 'button' && node.props.children === en.skillManagement.update)
  expect(!!update).toBe(available)
  if (update) { update.props.onClick(); expect(onUpdate).toHaveBeenCalledOnce() }
  const menu = nodes.find(node => node.type === 'dropdown')!.props.menu
  expect(menu.items.map((item: { key: string }) => item.key)).toEqual(available
    ? ['view', 'restore', 'remove'] : ['view', 'link', 'remove'])
})

it.each([undefined, 'github', 'modelscope'] as const)('keeps cards uniform without displaying provider=%s', provider => {
  const selected: Skill = { ...skill('card'), installation: provider ? { id: 'installation', source: {
    provider, repository: 'fixture/skills', ref: 'main', revision: 'a', selector_kind: 'branch', subdir: '', url: '' } } : undefined }
  const render = (onUpdate?: () => void) => {
    state.cursor = 0
    return SkillCard({ skill: selected, onToggle: vi.fn(), onUpdate })
  }
  expect(render().props.children.filter(Boolean)).toHaveLength(2)
  expect(elements(render()).some(node => ['GitHub', 'ModelScope'].includes(node.props.children))).toBe(false)
  for (const remote_status of ['available', 'failed', 'current', 'unchecked', 'pinned'] as const) {
    for (const local_status of ['clean', 'modified'] as const) {
      for (const onUpdate of [undefined, vi.fn()]) {
        selected.update = { remote_status, local_status }
        const rows = render(onUpdate).props.children.filter(Boolean)
        expect(rows).toHaveLength(2)
        const statuses = [remote_status === 'available' && !onUpdate ? en.skillManagement.available
          : remote_status === 'failed' ? en.skillManagement.checkFailed : '',
          local_status === 'modified' ? en.skillManagement.modified : ''].filter(Boolean)
        const statusTags = elements(rows[0]).find(node => node.type === SkillStatusTags)!
        const tags = elements(SkillStatusTags(statusTags.props)).filter(node => node.type === 'span' && Array.isArray(node.props.children))
        expect(tags.map(node => node.props.children[1])).toEqual(statuses)
        tags.forEach(tag => {
          expect(tag.props.className).toContain(tag.props.children[1] === en.skillManagement.modified
            ? 'bg-msa-fill-warning/60' : 'bg-msa-fill-2')
          expect(tag.props.className).toContain('font-normal text-msa-text-3/90')
          expect(tag.props.children[0].props.className).toContain('opacity-70')
          expect(tag.props.children[0].props.className).toContain(tag.props.children[1] === en.skillManagement.modified
            ? 'bg-msa-deco-yellow' : tag.props.children[1] === en.skillManagement.checkFailed ? 'bg-msa-deco-red' : 'bg-msa-deco-green2')
        })
        expect(elements(rows[1]).some(node => node.type === SkillStatusTags)).toBe(false)
        expect(elements(rows[0]).filter(node => node.type === 'button' && node.props.children === en.skillManagement.update))
          .toHaveLength(remote_status === 'available' && onUpdate ? 1 : 0)
      }
    }
  }
})

it.each<Scope>(['global', 'project:fixture'])('checks %s from the update menu and refreshes the matching resources', async scope => {
  state.skills = [skill('checkable')]
  vi.mocked(api.checkSkillUpdates).mockResolvedValue({ id: 'check', kind: 'checking', status: 'succeeded',
    result: [{ remote_status: 'current' }], error: null, completed: 1, total: 1 })
  const menu = elements(SkillUpdateMenu({ scope })).find(node => node.type === 'dropdown')!.props.menu
  expect(menu.items[0].disabled).toBe(false)
  await menu.items[0].onClick()
  expect(api.checkSkillUpdates).toHaveBeenCalledExactlyOnceWith(scope, true)
  expect(notifyApiChange).toHaveBeenCalledExactlyOnceWith({ path: '/api/skills',
    scopes: scope === 'global' ? undefined : [scope] })
  expect(state.info).toHaveBeenCalledWith(en.skillManagement.none)
})

it.each([true, false])('explains why update checking is disabled only when no skill is checkable (checkable=%s)', checkable => {
  state.skills = [{ ...skill('fixture'), capabilities: { can_check: checkable, can_link: !checkable } }]
  const menu = elements(SkillUpdateMenu({ scope: 'global' })).find(node => node.type === 'dropdown')!.props.menu
  expect(menu.items[0].disabled).toBe(!checkable)
  const tooltip = elements(menu.items[0].label).find(node => node.type === 'tooltip')
  expect(tooltip?.props.title).toBe(checkable ? undefined : en.skillManagement.noCheckableSkills)
  expect(tooltip ? tooltip.props.children.props.children : menu.items[0].label).toBe(en.skillManagement.checkNow)
})

it('writes the auto-check setting without forwarding the click to the menu', async () => {
  vi.mocked(api.setSkillManagementSettings).mockResolvedValue({ auto_check: false })
  const menu = elements(SkillUpdateMenu({ scope: 'global' })).find(node => node.type === 'dropdown')!.props.menu
  expect(menu.items[0].disabled).toBe(true)
  expect(menu.items[0].label.props.title).toBe(en.skillManagement.noCheckableSkills)
  expect(menu.items[1].label.props.checked).toBe(true)
  const stopPropagation = vi.fn()
  menu.items[1].label.props.onClick({ stopPropagation })
  expect(stopPropagation).toHaveBeenCalledOnce()
  await menu.items[1].label.props.onChange({ target: { checked: false } })
  expect(api.setSkillManagementSettings).toHaveBeenCalledExactlyOnceWith(false)
})

it.each([
  ['branch', 'disclosure'], ['branch', 'inline'], ['commit', 'disclosure'], ['commit', 'inline']
] as const)('shows %s source metadata in the %s layout', (selector_kind, variant) => {
  const source: SkillSource = { provider: 'modelscope', repository: 'iic/fun-denoise', ref: 'master',
    revision: '9855d3748828abcdef', selector_kind, subdir: '', url: 'https://modelscope.cn/skills/iic/fun-denoise' }
  const render = () => { state.cursor = 0; return elements(SkillSourceDetails({ source, variant })) }
  expect(render().filter(node => node.type === 'dt').map(node => node.props.children))
    .toEqual([variant === 'inline' ? en.skillManagement.sourceLink : en.skillManagement.source, en.skillManagement.directory,
      selector_kind === 'branch' ? en.skillManagement.branch : en.skillManagement.fixedVersion, en.skillManagement.commit])
  const link = render().find(node => node.type === 'a')!
  expect(link.props).toMatchObject({ href: source.url, target: '_blank', rel: 'noreferrer' })
  expect(elements(link).find(node => node.type === 'span')!.props.children)
    .toBe(source.url)
  expect(elements(link).find(node => node.type === 'link')!.props['aria-hidden']).toBe('true')
  expect(render().filter(node => node.type === 'dd').slice(1).map(node => node.props.children)).toEqual(['/', 'master', '9855d3748828'])
  const toggle = render().find(node => node.type === 'button')
  if (variant === 'inline') {
    expect(toggle).toBeUndefined()
    expect(render().some(node => node.type === AnimatedHeight)).toBe(false)
    return
  }
  expect(toggle!.props['aria-expanded']).toBe(false)
  expect(render().find(node => node.type === AnimatedHeight)!.props.open).toBe(false)
  toggle!.props.onClick()
  expect(render().find(node => node.type === 'button')!.props['aria-expanded']).toBe(true)
  expect(render().find(node => node.type === AnimatedHeight)!.props.open).toBe(true)
  expect(render().find(node => node.type === 'arrow-down')!.props.className).toContain('rotate-180')
  render().find(node => node.type === 'button')!.props.onClick()
  expect(render().find(node => node.type === AnimatedHeight)!.props.open).toBe(false)
})

function linkModal(scope: Scope, linkSkill?: Skill, onImported = vi.fn()) {
  state.cursor = 0
  return elements(SkillsFromLinkModal({ open: true, scope, linkSkill, onImported, onClose: vi.fn() }))
}

it.each([
  ['global', false, true, ['global']],
  ['project:fixture', false, false, ['global', 'project:fixture']],
  ['project:fixture', true, true, ['global', 'project:fixture']]
] as const)('gates the install target for scope=%s linking=%s', (scope, linking, disabled, targets) => {
  const select = linkModal(scope, linking ? { ...skill('linked'), scope } : undefined)
    .find(node => node.type === 'select')!
  expect(select.props.value).toBe(scope)
  expect(select.props.disabled).toBe(disabled)
  expect(select.props.options.map((option: { value: string }) => option.value)).toEqual(targets)
})

it.each([undefined, '', 'https://modelscope.cn/skills/iic/fun-denoise'])('fills the existing source URL without rewriting it (url=%s)', url => {
  const selected: Skill = { ...skill('tracked'), installation: url === undefined ? undefined : {
    id: 'installation', source: { provider: 'modelscope', repository: 'iic/fun-denoise', ref: 'master',
      revision: 'a', selector_kind: 'branch', subdir: '', url } } }
  if (selected.installation) {
    const nodes = linkModal('global', selected)
    expect(nodes.some(node => node.type === 'input')).toBe(false)
    expect(nodes.find(node => node.type === SkillSourceDetails)!.props)
      .toMatchObject({ source: selected.installation.source, variant: 'inline' })
    expect(elements(nodes[0].props.footer).some(node => node.type === 'msa-button')).toBe(false)
    nodes.find(node => node.type === 'button' && node.props.children === en.skillManagement.changeSource)!.props.onClick()
  }
  expect(linkModal('global', selected).find(node => node.type === 'input')!.props.value).toBe(url ?? '')
  expect(api.inspectSkillSource).not.toHaveBeenCalled()
})

it.each([true, false])('edits the pending source without requests for linked=%s', linked => {
  const initialSource = 'https://modelscope.cn/skills/replacement/skills/tree/master'
  const selected: Skill = { ...skill('tracked'), installation: linked ? { id: 'installation', source: {
    provider: 'github', repository: 'previous/skills', ref: 'main', revision: 'a', selector_kind: 'branch',
    subdir: '', url: 'https://github.com/previous/skills' } } : undefined }
  const render = () => {
    state.cursor = 0; state.effects = []
    return elements(SkillsFromLinkModal({ open: true, scope: selected.scope, linkSkill: selected, initialSource,
      onClose: vi.fn(), onImported: vi.fn() }))
  }
  render(); state.effects.forEach(effect => effect())
  const nodes = render()
  expect(nodes.find(node => node.type === 'modal')!.props.title).toBe(en.skillManagement.editSource)
  expect(nodes.find(node => node.type === 'input')!.props).toMatchObject({ value: initialSource, disabled: false })
  expect(nodes.some(node => node.type === SkillSourceDetails)).toBe(false)
  expect(nodes.find(node => node.type === 'select')!.props.disabled).toBe(true)
  expect(api.inspectSkillSource).not.toHaveBeenCalled()
  expect(api.applySkillPlan).not.toHaveBeenCalled()
})

it('resets the source draft on reopening and clears it for a new unlinked skill', () => {
  const selected: Skill = { ...skill('tracked'), installation: { id: 'installation', source: {
    provider: 'github', repository: 'fixture/skills', ref: 'main', revision: 'a',
    selector_kind: 'branch', subdir: '', url: 'https://github.com/fixture/skills' } } }
  const render = (open: boolean, linkSkill = selected, runEffects = false) => {
    state.cursor = 0; state.effects = []
    const nodes = elements(SkillsFromLinkModal({ open, scope: 'global', linkSkill,
      onClose: vi.fn(), onImported: vi.fn() }))
    if (runEffects) state.effects.forEach(effect => effect())
    return nodes
  }
  const change = () => render(true).find(node => node.type === 'button' && node.props.children === en.skillManagement.changeSource)!.props.onClick()
  render(true, selected, true)
  change()
  expect(render(true).find(node => node.type === 'input')!.props.value).toBe(selected.installation!.source.url)
  render(true).find(node => node.type === 'input')!.props.onChange({ target: { value: 'draft' } })
  render(false, selected, true)
  render(true, selected, true)
  expect(render(true).some(node => node.type === 'input')).toBe(false)
  change()
  expect(render(true).find(node => node.type === 'input')!.props.value).toBe(selected.installation!.source.url)
  render(true, skill('unlinked'), true)
  expect(render(true, skill('unlinked')).find(node => node.type === 'input')!.props.value).toBe('')
})

it('prepares a replacement source for a tracked skill without installing before diff confirmation', async () => {
  const source: SkillSource = { provider: 'github', repository: 'replacement/skills', ref: 'main',
    revision: 'b', selector_kind: 'branch', subdir: '', url: '' }
  const selected: Skill = { ...skill('tracked'), installation: { id: 'installation', source } }
  const preview: SkillSourcePreview = { id: 'snapshot', expires_at: '', source,
    candidates: [{ id: 'candidate', name: 'tracked', description: '', subdir: '',
      runtime_skill_id: 'tracked', conflict: 'ALREADY_INSTALLED' }] }
  const plan = { id: 'plan', kind: 'link' as const, items: [], expires_at: '' }
  vi.mocked(api.inspectSkillSource).mockResolvedValue({ id: 'inspect', kind: 'resolving', status: 'succeeded',
    result: preview, error: null, completed: 1, total: 1 })
  vi.mocked(api.prepareSkillLink).mockResolvedValue({ id: 'prepare', kind: 'preparing', status: 'succeeded',
    result: plan, error: null, completed: 1, total: 1 })
  const onPrepared = vi.fn()
  const render = () => {
    state.cursor = 0
    return elements(SkillsFromLinkModal({ open: true, scope: 'global', linkSkill: selected,
      onClose: vi.fn(), onImported: vi.fn(), onPrepared }))
  }
  const submit = () => elements(render().find(node => node.type === 'modal')!.props.footer)
    .find(node => node.type === 'msa-button')!.props.onClick()
  render().find(node => node.type === 'button' && node.props.children === en.skillManagement.changeSource)!.props.onClick()
  render().find(node => node.type === 'input')!.props.onChange({ target: { value: 'replacement' } })
  await submit()
  expect(render().find(node => node.type === 'select')!.props.disabled).toBe(true)
  expect(render().find(node => node.type === 'radio')!.props).toMatchObject({ disabled: false, checked: true })
  expect(render().some(node => node.props.children === en.skillManagement.alreadyInstalled)).toBe(false)
  await submit()
  expect(api.prepareSkillLink).toHaveBeenCalledExactlyOnceWith(selected.id, preview.id, 'candidate')
  expect(onPrepared).toHaveBeenCalledExactlyOnceWith(plan)
  expect(api.applySkillPlan).not.toHaveBeenCalled()
})

it.each([false, true])('shows the linked location without requests, then manually validates without accepting a late result after close=%s', async close => {
  const source: SkillSource = { provider: 'modelscope', repository: 'fixture/skills', ref: 'main', revision: 'a',
    selector_kind: 'branch', subdir: '', url: 'https://modelscope.cn/skills/fixture/skills' }
  const selected = { ...skill('tracked'), scope: 'project:fixture' as Scope, installation: { id: 'installation', source } }
  const preview: SkillSourcePreview = { id: 'snapshot', expires_at: '', source,
    candidates: [{ id: 'candidate', name: 'tracked', description: '', subdir: '', runtime_skill_id: 'tracked' }] }
  let finish!: (value: any) => void
  vi.mocked(api.inspectSkillSource).mockReturnValue(new Promise(resolve => { finish = resolve }))
  const render = (open = true) => {
    state.cursor = 0; state.effects = []
    return elements(SkillsFromLinkModal({ open, scope: selected.scope, linkSkill: selected,
      onClose: vi.fn(), onImported: vi.fn() }))
  }
  render(); state.effects.forEach(effect => effect())
  expect(api.inspectSkillSource).not.toHaveBeenCalled()
  const nodes = render()
  expect(nodes[0].props.title).toBe(en.skillManagement.sourceDetails)
  expect(nodes.some(node => node.props.children === en.skillManagement.linkedTo)).toBe(true)
  expect(nodes.some(node => node.props.children === en.skillManagement.linkedSource)).toBe(false)
  expect(nodes.some(node => node.type === 'h3')).toBe(false)
  expect(nodes.find(node => node.type === 'dd')!.props.children.join('')).toBe(`${en.resources.projectSkills} / ${selected.name}`)
  expect(nodes.find(node => node.type === SkillSourceDetails)!.props).toMatchObject({ source, variant: 'inline' })
  nodes.find(node => node.type === 'button' && node.props.children === en.skillManagement.changeSource)!.props.onClick()
  const input = render().find(node => node.type === 'input')!
  expect(input.props).toMatchObject({ value: source.url, disabled: false })
  const inspecting = input.props.onPressEnter()
  expect(api.inspectSkillSource).toHaveBeenCalledExactlyOnceWith(selected.scope, source.url)
  if (close) { render(false); state.effects.forEach(effect => effect()) }
  finish({ result: preview })
  await inspecting
  await vi.waitFor(() => {
    expect(render(!close).some(node => node.type === 'radio')).toBe(!close)
    if (!close) expect(elements(render().find(node => node.type === 'modal')!.props.footer)
      .find(node => node.type === 'msa-button')!.props.loading).toBe(false)
  })
  expect(api.prepareSkillLink).not.toHaveBeenCalled()
  expect(api.applySkillPlan).not.toHaveBeenCalled()
})

it.each(['link', 'update', 'restore'] as const)('shows the %s confirmation layout and only writes on final confirmation', async kind => {
  const selected = skill('tracked')
  const plan = { id: 'plan', kind, expires_at: '', items: [{ id: 'item', name: selected.name,
    runtime_skill_id: selected.id, local_status: 'clean' as const,
    source: { provider: 'github' as const, repository: 'fixture/skills', ref: 'main', revision: 'b',
      selector_kind: 'branch' as const, subdir: '', url: '' },
    changes: ['SKILL.md', 'metadata.json'].map(path => ({ path, kind: 'modified' as const, binary: false, old_size: 10, new_size: 12 })) }] }
  vi.mocked(api.prepareSkillUpdate).mockResolvedValue({ result: plan } as any)
  vi.mocked(api.applySkillPlan).mockResolvedValue({ result: [{ item_id: 'item', status: 'succeeded' }] } as any)
  const onApplied = vi.fn(), onCancel = vi.fn()
  const render = () => {
    state.cursor = 0; state.effects = []
    return elements(SkillUpdatePanel({ skill: selected, kind, initialPlan: kind === 'link' ? plan : undefined, onApplied, onCancel }))
  }
  const preparing = render()
  expect(preparing.find(node => node.props.role === 'status')!.props['aria-busy']).toBe(true)
  expect(preparing.filter(node => node.type === 'deferred-skeleton').map(node => node.props.rows)).toEqual([8, 6, 5])
  expect(preparing.some(node => node.type === 'span' && node.props.children === en.skillManagement.loading)).toBe(true)
  expect(preparing.find(node => node.type === 'msa-button')!.props.disabled).toBe(true)
  expect(preparing.some(node => node.type === 'empty')).toBe(false)
  await state.effects[0]()
  await vi.waitFor(() => expect(render().some(node => node.type === 'button' && node.props['aria-pressed'])).toBe(true))
  expect(render().some(node => node.props.role === 'status')).toBe(false)
  expect(render().some(node => node.type === 'deferred-skeleton')).toBe(false)
  const cards = () => render().filter(node => typeof node.type === 'function' && node.type.name === 'SkillDiffCard')
  expect(render().some(node => node.props.className?.includes('md:flex-row'))).toBe(true)
  expect(cards().map(node => [node.props.file.path, node.props.expanded])).toEqual([['SKILL.md', true], ['metadata.json', true]])
  expect(render().find(node => node.type === 'msa-button')!.props.disabled).toBe(kind === 'link')
  cards()[0].props.onReady(plan.id, 'SKILL.md')
  cards()[0].props.onToggle()
  expect(cards()[0].props.expanded).toBe(false)
  const scrollIntoView = vi.fn()
  render().find(node => node.props['data-skill-diff'] === 'metadata.json')!.props.ref({ scrollIntoView })
  render().find(node => node.type === 'button' && node.props['aria-pressed'] === false)!.props.onClick()
  expect(cards()[1].props.expanded).toBe(true)
  vi.stubGlobal('window', { matchMedia: () => ({ matches: true }) })
  try { render(); state.effects[1]() } finally { vi.unstubAllGlobals() }
  expect(scrollIntoView).toHaveBeenCalledExactlyOnceWith({ block: 'start', behavior: 'auto' })
  expect(render().find(node => node.type === 'msa-button')!.props.disabled).toBe(kind === 'link')
  cards()[1].props.onReady('old-plan', 'metadata.json')
  expect(render().find(node => node.type === 'msa-button')!.props.disabled).toBe(kind === 'link')
  cards()[1].props.onReady(plan.id, 'metadata.json')
  expect(api.applySkillPlan).not.toHaveBeenCalled()
  expect(render().some(node => node.type === 'empty')).toBe(false)
  const submit = render().find(node => node.type === 'msa-button')!
  expect(submit.props.disabled).toBe(false)
  expect(submit.props.children).toBe(kind === 'link' ? en.skillManagement.replaceAndLink : en.skillManagement[kind])
  await submit.props.onClick()
  expect(api.applySkillPlan).toHaveBeenCalledExactlyOnceWith(plan.id, expect.any(String), 'abort')
  expect(onApplied).toHaveBeenCalledOnce()
})

it('restores unlinked local history with its backup date and irreversible notice', async () => {
  const selected = { ...skill('local'), backup_at: '2026-12-17T00:00:00Z' }
  const plan: SkillPlan = { id: 'restore-local', kind: 'restore', expires_at: '', items: [{ id: 'item', name: selected.name,
    runtime_skill_id: selected.id, local_status: 'modified', source: null, changes: [] }] }
  vi.mocked(api.prepareSkillUpdate).mockResolvedValue({ result: plan } as any)
  vi.mocked(api.applySkillPlan).mockResolvedValue({ result: [{ item_id: 'item', status: 'succeeded' }] } as any)
  const render = () => {
    state.cursor = 0; state.effects = []
    return elements(SkillUpdatePanel({ skill: selected, kind: 'restore', onApplied: vi.fn(), onCancel: vi.fn() }))
  }
  render(); await state.effects[0]()
  await vi.waitFor(() => expect(render().some(node => node.props.children === en.skillManagement.restoreNotice)).toBe(true))
  const nodes = render()
  expect(nodes.some(node => node.type === SkillSourceDetails)).toBe(false)
  expect(nodes.some(node => node.props.children === en.skillManagement.overwriteNotice)).toBe(false)
  expect(nodes.some(node => node.props.children === en.skillManagement.restoreTarget.replace('{date}', new Date(selected.backup_at).toLocaleString()))).toBe(true)
  const submit = nodes.find(node => node.type === 'msa-button')!
  expect(submit.props.disabled).toBe(false)
  await submit.props.onClick()
  expect(api.applySkillPlan).toHaveBeenCalledExactlyOnceWith(plan.id, expect.any(String), 'replace')
})

it.each(['modified', 'added', 'removed', 'binary'] as const)('loads an expanded %s diff once and numbers only the corresponding file lines', async kind => {
  const binary = kind === 'binary'
  const plan: SkillPlan = { id: 'card-plan', kind: 'link', expires_at: '', items: [{ id: 'item', name: 'tracked',
    runtime_skill_id: 'tracked', local_status: 'clean', source: { provider: 'github', repository: 'fixture/skills',
      ref: 'main', revision: 'b', selector_kind: 'branch', subdir: '', url: '' },
    changes: [{ path: 'SKILL.md', kind: kind === 'binary' ? 'modified' : kind, binary, old_size: 10, new_size: 12 }] }] }
  SkillUpdatePanel({ skill: skill('tracked'), kind: 'link', initialPlan: plan, onApplied: vi.fn(), onCancel: vi.fn() })
  await state.effects[0]()
  state.cursor = 0
  const node = elements(SkillUpdatePanel({ skill: skill('tracked'), kind: 'link', initialPlan: plan,
    onApplied: vi.fn(), onCancel: vi.fn() })).find(node => typeof node.type === 'function' && node.type.name === 'SkillDiffCard')!
  const Card = node.type as (props: any) => ReactNode
  const onReady = vi.fn()
  let expanded = false
  state.values = []
  const render = () => { state.cursor = 0; state.effects = []; return elements(Card({ ...node.props, expanded, onReady })) }
  const status = render().find(node => typeof node.type === 'function' && node.type.name === 'FileChangeStatus')!
  const Status = status.type as (props: any) => ReactElement<any>
  for (const [kind, icon, color] of [['added', 'add', 'text-msa-deco-green2'], ['modified', 'plus-minus', 'text-msa-deco-yellow'], ['removed', 'minus', 'text-msa-text-danger']]) {
    const view = Status({ kind })
    expect(view.props.className).toContain(color)
    expect(elements(view).some(node => node.type === icon && node.props['aria-hidden'] === 'true')).toBe(true)
  }
  vi.mocked(api.skillPlanDiff).mockResolvedValue({ path: 'SKILL.md', binary,
    diff: binary ? null : '--- before/SKILL.md\n+++ after/SKILL.md\n' + (kind === 'added' ? '@@ -0,0 +1,2 @@\n+first\n+second' : kind === 'removed' ? '@@ -1,2 +0,0 @@\n-first\n-second'
      : '@@ -8,3 +12,4 @@\n context\n--- literal\n+after\n+++ literal\n end\n\\ No newline at end of file\n@@ -30 +40 @@\n-tail\n+tail'), truncated: !binary })
  render(); state.effects[0]()
  expect(api.skillPlanDiff).not.toHaveBeenCalled()
  expanded = true
  render(); state.effects[0]()
  await vi.waitFor(() => expect(onReady).toHaveBeenCalledExactlyOnceWith(plan.id, 'SKILL.md'))
  expect(render().some(node => node.type === 'code-editor')).toBe(false)
  const preview = render().find(node => node.type === 'pre')
  if (binary) {
    expect(preview).toBeUndefined()
    expect(render().some(node => node.props.children === en.skillManagement.binary)).toBe(true)
  } else if (kind === 'modified') {
    const lines = elements(preview).filter(node => node.props['data-diff-content'] !== undefined)
    expect(lines.map(node => node.props.children)).toEqual(['@@ -8,3 +12,4 @@',
      ' context', '--- literal', '+after', '+++ literal', ' end', '\\ No newline at end of file', '@@ -30 +40 @@', '-tail', '+tail'])
    const columns = (side: string) => elements(preview).filter(node => node.props[`data-diff-${side}-line`] !== undefined)
    expect(columns('old').map(node => node.props.children)).toEqual(['', 8, 9, '', '', 10, '', '', 30, ''])
    expect(columns('new').map(node => node.props.children)).toEqual(['', 12, '', 13, 14, 15, '', '', '', 40])
    expect([...columns('old'), ...columns('new')].every(node => node.props['aria-hidden'] === true && node.props.className.includes('select-none'))).toBe(true)
    const rows = preview!.props.children
    expect(rows[0].props.className).toContain('bg-msa-fill-2')
    expect(rows[1].props.className).not.toContain('bg-msa-fill-green')
    expect(rows[2].props.className).toContain('bg-msa-fill-error text-msa-text-danger')
    expect(rows[3].props.className).toContain('bg-msa-fill-green text-msa-deco-green2')
    expect(rows[4].props.className).toContain('bg-msa-fill-green text-msa-deco-green2')
    expect(render().some(node => node.props.children === en.skillManagement.truncated)).toBe(true)
  } else {
    const columns = (side: string) => elements(preview).filter(node => node.props[`data-diff-${side}-line`] !== undefined).map(node => node.props.children)
    expect(columns('old')).toEqual(kind === 'removed' ? ['', 1, 2] : ['', '', ''])
    expect(columns('new')).toEqual(kind === 'added' ? ['', 1, 2] : ['', '', ''])
  }
  expanded = false; render(); state.effects[0]()
  render().find(node => node.type === AnimatedHeight)!.props.onClosed()
  expect(render().some(node => node.type === 'pre')).toBe(false)
  expanded = true; render(); state.effects[0]()
  expect(api.skillPlanDiff).toHaveBeenCalledExactlyOnceWith(plan.id, 'item', 'SKILL.md')
})

it.each([false, true])('retries diff failures but ignores disposed=%s results', async disposed => {
  const file = { path: 'run.sh', kind: 'modified' as const, binary: false, old_size: 10, new_size: 10 }
  const plan: SkillPlan = { id: 'plan', kind: 'link', expires_at: '', items: [{ id: 'item', name: 'tracked',
    runtime_skill_id: 'tracked', local_status: 'clean', source: { provider: 'github', repository: 'fixture/skills',
      ref: 'main', revision: 'b', selector_kind: 'branch', subdir: '', url: '' }, changes: [file] }] }
  const props = { skill: skill('tracked'), kind: 'link' as const, initialPlan: plan, onApplied: vi.fn(), onCancel: vi.fn() }
  SkillUpdatePanel(props); await state.effects[0](); state.cursor = 0
  const card = elements(SkillUpdatePanel(props)).find(node => typeof node.type === 'function' && node.type.name === 'SkillDiffCard')!
  const Card = card.type as (props: any) => ReactNode
  state.values = []
  const onReady = vi.fn()
  const render = () => { state.cursor = 0; state.effects = []; return elements(Card({ ...card.props, onReady })) }
  let resolve!: (value: any) => void
  if (disposed) vi.mocked(api.skillPlanDiff).mockReturnValueOnce(new Promise(done => { resolve = done }))
  else vi.mocked(api.skillPlanDiff).mockRejectedValueOnce(new Error('failed'))
  render()
  const cleanup = state.effects[0]() as () => void
  if (disposed) cleanup()
  else {
    await vi.waitFor(() => expect(render().some(node => node.props.role === 'alert')).toBe(true))
    expect(onReady).not.toHaveBeenCalled()
    vi.mocked(api.skillPlanDiff).mockResolvedValueOnce({ path: file.path, binary: false,
      diff: 'old mode 100644\nnew mode 100755', truncated: false })
    render().find(node => node.type === 'button' && node.props.children === en.skillManagement.retry)!.props.onClick()
    render(); state.effects[0]()
    await vi.waitFor(() => expect(onReady).toHaveBeenCalledExactlyOnceWith(plan.id, file.path))
    const preview = render().find(node => node.type === 'pre')
    expect(elements(preview).filter(node => node.props['data-diff-content'] !== undefined).map(node => node.props.children))
      .toEqual(['old mode 100644', 'new mode 100755'])
    expect(elements(preview).filter(node => node.props['data-diff-old-line'] !== undefined || node.props['data-diff-new-line'] !== undefined)
      .every(node => node.props.children === '')).toBe(true)
    expect(render().some(node => node.props.role === 'alert')).toBe(false)
    return
  }
  resolve({ path: file.path, binary: false, diff: '', truncated: false })
  await Promise.resolve()
  expect(onReady).not.toHaveBeenCalled()
  expect(render().some(node => node.type === 'code-editor')).toBe(false)
})

it.each((['link', 'update', 'restore'] as const).flatMap(kind =>
  (['clean', 'modified', 'unknown'] as const).map(local_status => ({ kind, local_status }))
))('shows the $kind empty state and preserves confirmation rules for local_status=$local_status', async ({ kind, local_status }) => {
  const source: SkillSource = { provider: 'github', repository: 'fixture/skills', url: 'https://github.com/fixture/skills',
    ref: 'main', revision: 'b', selector_kind: 'branch', subdir: '' }
  const selected = { ...skill('tracked'), installation: { id: 'installation', source } }
  const plan: SkillPlan = { id: 'plan', kind, expires_at: '', items: [{ id: 'item', name: selected.name,
    runtime_skill_id: selected.id, local_status, source: { ...source, url: `${source.url}/tree/main` }, changes: [] }] }
  vi.mocked(api.prepareSkillUpdate).mockResolvedValue({ result: plan } as any)
  vi.mocked(api.applySkillPlan).mockResolvedValue({ result: [{ item_id: 'item', status: 'succeeded' }] } as any)
  const onApplied = vi.fn()
  const render = () => {
    state.cursor = 0; state.effects = []
    return elements(SkillUpdatePanel({ skill: selected, kind, initialPlan: kind === 'link' ? plan : undefined, onApplied, onCancel: vi.fn() }))
  }
  render(); await state.effects[0]()
  await vi.waitFor(() => expect(render().some(node => node.type === 'empty')).toBe(true))
  const nodes = render()
  expect(nodes.find(node => node.type === 'empty')?.props).toMatchObject({ size: 'md', description: en.skillManagement.noFileChanges })
  expect(nodes.some(node => node.type === 'p' && node.props.children === en.skillManagement.noFileChangesHint)).toBe(kind === 'link')
  expect(nodes.some(node => node.type === 'button' && node.props['aria-pressed'] !== undefined)).toBe(false)
  expect(api.skillPlanDiff).not.toHaveBeenCalled()
  expect(api.applySkillPlan).not.toHaveBeenCalled()
  const submit = nodes.find(node => node.type === 'msa-button')!
  const disabled = kind === 'update' && local_status === 'clean'
  expect(submit.props.disabled).toBe(disabled)
  expect(submit.props.children).toBe(kind === 'link' ? en.skillManagement.replaceAndLink
    : kind === 'restore' ? en.skillManagement.restore
      : local_status === 'clean' ? en.skillManagement.update : en.skillManagement.overwriteUpdate)
  if (disabled) return
  await submit.props.onClick()
  expect(api.applySkillPlan).toHaveBeenCalledExactlyOnceWith(plan.id, expect.any(String), local_status === 'clean' ? 'abort' : 'replace')
  expect(onApplied).toHaveBeenCalledOnce()
})

it('locks the preview target until changing the source and installs into the newly selected scope', async () => {
  const preview: SkillSourcePreview = { id: 'snapshot', expires_at: '', source: { kind: 'collection',
    provider: 'modelscope', repository: 'fixture', title: 'Fixture', url: '' },
    candidates: [{ id: 'candidate', name: 'fixture', description: '', subdir: '', runtime_skill_id: 'fixture' }] }
  vi.mocked(api.inspectSkillSource).mockResolvedValue({ id: 'inspect', kind: 'resolving', status: 'succeeded',
    result: preview, error: null, completed: 1, total: 1 })
  vi.mocked(api.prepareSkillInstall).mockResolvedValue({ id: 'prepare', kind: 'preparing', status: 'succeeded',
    result: { id: 'plan', kind: 'install', items: [], expires_at: '' }, error: null, completed: 1, total: 1 })
  vi.mocked(api.applySkillPlan).mockResolvedValue({ id: 'apply', kind: 'applying', status: 'succeeded',
    result: [{ item_id: 'candidate', status: 'succeeded' }], error: null, completed: 1, total: 1 })
  const onImported = vi.fn()
  const render = () => linkModal('project:fixture', undefined, onImported)
  const submit = () => elements(render().find(node => node.type === 'modal')!.props.footer)
    .find(node => node.type === 'msa-button')!.props.onClick()
  render().find(node => node.type === 'input')!.props.onChange({ target: { value: 'source' } })
  const inspecting = submit()
  expect(render().find(node => node.type === 'select')!.props.disabled).toBe(true)
  await inspecting
  expect(render().some(node => node.type === 'input')).toBe(false)
  expect(render().find(node => node.type === 'select')!.props.disabled).toBe(true)
  expect(render().find(node => node.type === 'select')!.props.value).toBe('project:fixture')
  render().find(node => node.type === 'button' && node.props.children === en.skillManagement.changeSource)!.props.onClick()
  expect(render().find(node => node.type === 'select')!.props.disabled).toBe(false)
  render().find(node => node.type === 'select')!.props.onChange('global')
  expect(render().find(node => node.type === 'input')!.props.value).toBe('source')
  expect(render().find(node => node.type === 'select')!.props.value).toBe('global')
  await submit()
  await submit()
  expect(api.inspectSkillSource).toHaveBeenNthCalledWith(1, 'project:fixture', 'source')
  expect(api.inspectSkillSource).toHaveBeenNthCalledWith(2, 'global', 'source')
  expect(api.prepareSkillInstall).toHaveBeenCalledExactlyOnceWith('global', 'snapshot', ['candidate'])
  expect(onImported).toHaveBeenCalledOnce()
})
