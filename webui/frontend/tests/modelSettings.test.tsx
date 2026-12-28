import { beforeEach, expect, it, vi } from 'vitest'
import { isValidElement, type ComponentProps, type ReactElement } from 'react'
import en from '~/lib/locales/en.json'

const ui = vi.hoisted(() => ({ slots: [] as unknown[], cursor: 0, effects: [] as (() => void)[],
  providers: { items: [{ id: 'one', name: 'One', enabled: true }, { id: 'two', name: 'Two', enabled: true }] },
  models: { items: ['a', 'b', 'c'].map(id => ({ id, name: id, provider_id: 'one' })) },
  settings: { items: { default_provider_id: 'one', default_model_id: 'a' }, refreshing: false, failed: false } }))
vi.mock('react', async original => ({ ...await original<typeof import('react')>(),
  useRef: (value: unknown) => ui.slots[ui.cursor++] ??= { current: value },
  useState: (value: unknown) => {
    const slot = ui.cursor++
    if (!(slot in ui.slots)) ui.slots[slot] = typeof value === 'function' ? value() : value
    return [ui.slots[slot], (next: unknown) => { ui.slots[slot] = typeof next === 'function' ? next(ui.slots[slot]) : next }]
  },
  useMemo: (fn: () => unknown) => fn(), useCallback: (fn: unknown) => fn,
  useEffect: (effect: () => void) => { ui.effects.push(effect) }
}))
vi.mock('react-router', () => ({ useSearchParams: () => [new URLSearchParams()], useNavigate: () => vi.fn() }))
vi.mock('~/lib/i18n', () => ({ useT: () => ({ t: en }) }))
vi.mock('~/lib/resources', () => ({ useProviders: () => ui.providers, useModels: () => ui.models,
  useAgentSettings: () => ui.settings, loadResourceSnapshot: vi.fn() }))
vi.mock('~/components/models/AddProviderModal', () => ({ AddProviderModal: () => null }))
vi.mock('~/components/models/ModelEditModal', () => ({ ModelEditModal: () => null }))
vi.mock('~/components/models/CatalogSettings', () => ({ CatalogSettings: () => null }))
vi.mock('~/components/models/ModelCapabilities', async original => ({
  ...await original<typeof import('~/components/models/ModelCapabilities')>(), ModelCapabilities: () => null
}))
vi.mock('~/components/common/CodeEditor', () => ({ CodeEditor: () => null }))
vi.mock('~/components/models/ProviderTags', () => ({ ProviderTags: () => null }))
vi.mock('~/components/models/ProviderLogo', () => ({ ProviderLogo: () => null }))
vi.mock('~/components/common/EmptyState', () => ({ EmptyState: () => null, EmptyStateAction: () => null }))
vi.mock('~/components/common/ScrollArea', () => ({ ScrollArea: () => null }))
vi.mock('~/components/common/KeyStatus', () => ({ KeyStatusTag: () => null }))
vi.mock('~/components/common/DeferredSkeleton', () => ({ DeferredSkeleton: () => null }))
vi.mock('~/assets/icons/edit.svg?react', () => ({ default: () => null }))
vi.mock('~/assets/icons/delete.svg?react', () => ({ default: () => null }))
vi.mock('~/assets/icons/add.svg?react', () => ({ default: () => null }))
vi.mock('~/assets/icons/jump.svg?react', () => ({ default: () => null }))
vi.mock('~/assets/icons/back.svg?react', () => ({ default: () => null }))
vi.mock('~/components/common/PillButton', () => ({ PillButton: () => null }))
import ModelsSettings from '~/routes/settings/models'
import { ModelSelector } from '~/components/common/ModelSelector'
import { ModelEditModal } from '~/components/models/ModelEditModal'
import { IconButton } from '~/components/common/IconButton'
import { App, Form, Input, Modal, Select } from 'antd'
import { api, waitForApiWrites } from '~/lib/api'

type Props = { value: string; onChange: (value: string) => Promise<void>; draggable?: boolean;
  onDragStart: (event: unknown) => void; onDrop: (event: unknown) => void; children?: unknown }
function render() {
  ui.cursor = 0
  ui.effects = []
  const nodes: ReactElement<Props>[] = []
  const visit = (child: unknown) => {
    if (Array.isArray(child)) child.forEach(visit)
    else if (isValidElement<Props>(child)) { nodes.push(child); visit(child.props.children) }
  }
  visit(ModelsSettings())
  return { selects: nodes.filter(node => node.type === Select), rows: nodes.filter(node => node.props.draggable) }
}
beforeEach(() => { ui.slots = []; vi.stubGlobal('window', new EventTarget()); ui.settings.items.default_model_id = 'a' })

it('shows the saved catalog failure and replaces it with the latest request outcome', async () => {
  const { CatalogSettings } = await vi.importActual<typeof import('~/components/models/CatalogSettings')>(
    '~/components/models/CatalogSettings')
  const status = { active: { revision: 'current', fetched_at: null }, pending: null,
    policy: 'local' as const, updating: false, last_check: { result: 'failed', error_type: 'TimeoutError' } }
  vi.spyOn(api, 'getCatalogStatus').mockResolvedValue(status)
  vi.spyOn(api, 'updateCatalog')
    .mockResolvedValueOnce({ ...status, result: 'failed', error_code: 'certificate' })
    .mockRejectedValueOnce(new Error('private URL'))
    .mockResolvedValueOnce({ ...status, result: 'updated', last_check: { result: 'updated' } })
  const display = () => {
    ui.cursor = 0
    const children = CatalogSettings()!.props.children as ReactElement<{
      role?: string; children?: string; onClick?: () => Promise<void>
    }>[]
    return { message: children.find(node => node.props.role === 'status')!.props.children,
      update: children.find(node => node.props.onClick)!.props.onClick! }
  }
  ui.cursor = 0
  ui.effects = []
  CatalogSettings()
  ui.effects[0]()
  await vi.waitFor(() => expect(display().message).toBe(en.settings.catalogFailedTimeout))
  for (const expected of [en.settings.catalogFailedCertificate, en.settings.catalogFailed, en.settings.catalogCurrent]) {
    await display().update()
    expect(display().message).toBe(expected)
  }
})

it.each(['cancel', 'save'] as const)('returns from model editing without changing the pending or active selection on %s', outcome => {
  const onSelectModel = vi.fn()
  const renderPicker = () => {
    ui.cursor = 0
    const nodes: ReactElement<{ children?: unknown; content?: unknown }>[] = []
    const visit = (child: unknown) => {
      if (Array.isArray(child)) child.forEach(visit)
      else if (isValidElement<{ children?: unknown; content?: unknown }>(child)) {
        nodes.push(child); visit(child.props.children); visit(child.props.content)
      }
    }
    visit(ModelSelector({ models: ui.models.items as never, providers: ui.providers.items as never,
      settings: ui.settings.items as never, onSelectModel, onThinkingChange: vi.fn() }))
    return {
      change: nodes.find(node => Array.isArray(node.props.children)
        && node.props.children.includes(en.modelsAdmin.changeModel)) as ReactElement<{ onClick: () => void }>,
      picker: nodes.find(node => node.type === Modal) as ReactElement<ComponentProps<typeof Modal>>,
      editor: nodes.find(node => node.type === ModelEditModal) as ReactElement<ComponentProps<typeof ModelEditModal>>,
      buttons: nodes.filter(node => node.type === 'button') as ReactElement<ComponentProps<'button'>>[],
      edits: nodes.filter(node => node.type === IconButton) as ReactElement<ComponentProps<typeof IconButton>>[]
    }
  }
  renderPicker().change.props.onClick()
  renderPicker().buttons.find(node => node.props.title === 'b')!.props.onClick!({} as never)
  renderPicker().edits.find(node => node.props['aria-label']?.endsWith(': c'))!.props.onClick!({} as never)
  const editing = renderPicker()
  expect(editing.picker.props.open).toBe(false)
  expect(editing.editor.props.open).toBe(true)
  expect(editing.editor.props.model?.id).toBe('c')
  expect(onSelectModel).not.toHaveBeenCalled()
  if (outcome === 'save') editing.editor.props.onSaved({ ...ui.models.items[2], display_name: 'Edited C' } as never)
  else editing.editor.props.onClose()
  const returned = renderPicker()
  expect(returned.editor.props.open).toBe(false)
  expect(returned.picker.props.open).toBe(true)
  expect(returned.buttons.filter(node => node.props['aria-pressed']).map(node => node.props.title)).toEqual(['One', 'b'])
  expect(ui.settings.items.default_model_id).toBe('a')
  expect(onSelectModel).not.toHaveBeenCalled()
  returned.picker.props.onOk!({} as never)
  expect(onSelectModel).toHaveBeenCalledExactlyOnceWith('one', 'b')
})

it('keeps raw context-limit text and rejects invalid values before saving', async () => {
  vi.spyOn(Form, 'useForm').mockReturnValue([{} as never])
  vi.spyOn(Form, 'useWatch').mockReturnValue('')
  vi.spyOn(App, 'useApp').mockReturnValue({ message: {} } as never)
  const { ModelEditModal } = await vi.importActual<typeof import('~/components/models/ModelEditModal')>(
    '~/components/models/ModelEditModal')
  const dialog = ModelEditModal({
    open: true, model: null, defaultProvider: null, providers: [], onClose: vi.fn(), onSaved: vi.fn()
  })
  const field = dialog.props.children.props.children.find(
    (child: ReactElement<{ name?: string }>) => child.props.name === 'context_limit') as ReactElement<{
      children: ReactElement; rules: { validator: (rule: unknown, value: string) => Promise<void> }[]
    }>
  expect(field.props.children.type).toBe(Input)
  const validate = (value: string) => field.props.rules[0].validator({}, value)
  for (const value of ['abc', '1024.5', '1023', '100000001']) await expect(validate(value)).rejects.toThrow('integer')
  for (const value of ['', '1024', '2048', '100000000']) await expect(validate(value)).resolves.toBeUndefined()
})

it('keeps the latest default model while older writes and resource refreshes complete', async () => {
  let finish!: (value: Awaited<ReturnType<typeof api.putAgentSettings>>) => void
  const put = vi.spyOn(api, 'putAgentSettings').mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    .mockResolvedValue({ ...ui.settings.items, default_model_id: 'c' } as never)
  const first = render().selects[1].props.onChange('b')
  const second = render().selects[1].props.onChange('c')
  expect(render().selects[1].props.value).toBe('c')
  ui.effects.forEach(effect => effect())
  expect(render().selects[1].props.value).toBe('c')
  finish({ ...ui.settings.items, default_model_id: 'b' } as never)
  await first
  expect(render().selects[1].props.value).toBe('c')
  await second
  expect(put.mock.calls.map(([patch]) => patch)).toEqual([{ default_model_id: 'b' }, { default_model_id: 'c' }])
})

it('keeps a newer provider draft over the response to a previous model selection', async () => {
  let finish!: (value: Awaited<ReturnType<typeof api.putAgentSettings>>) => void
  vi.spyOn(api, 'putAgentSettings').mockImplementation(() => new Promise(resolve => { finish = resolve }))
  const pending = render().selects[1].props.onChange('b')
  render().selects[0].props.onChange('two')
  finish({ ...ui.settings.items, default_model_id: 'b' } as never)
  await pending
  render(); ui.effects.forEach(effect => effect())
  expect(render().selects.map(select => select.props.value)).toEqual(['two', undefined])
})

it('serializes provider reorders without rolling back a newer drag after an older failure', async () => {
  let fail!: (error: Error) => void
  const reorder = vi.spyOn(api, 'reorderProviders').mockImplementationOnce(() => new Promise((_, reject) => { fail = reject }))
    .mockResolvedValue(undefined as never)
  const list = vi.spyOn(api, 'listProviders')
  const event = { dataTransfer: {}, preventDefault: vi.fn() }
  const drag = () => { render().rows[0].props.onDragStart(event); render().rows[1].props.onDrop(event) }
  drag(); drag()
  await vi.waitFor(() => expect(reorder).toHaveBeenCalledOnce())
  render(); ui.effects.forEach(effect => effect())
  expect(render().rows.map(row => row.key)).toEqual(['one', 'two'])
  fail(new Error('old failure'))
  await waitForApiWrites('provider-order')
  expect(reorder.mock.calls.map(([ids]) => ids)).toEqual([['two', 'one'], ['one', 'two']])
  expect(list).not.toHaveBeenCalled()
})
