import { beforeEach, expect, it, vi } from 'vitest'
import type { ReactElement } from 'react'
import type { NotificationArgsProps, ButtonProps } from 'antd'
import en from '~/lib/locales/en.json'

const ui = vi.hoisted(() => ({ slots: [] as unknown[], cursor: 0,
  effects: [] as (() => void | (() => void))[],
  notification: { open: vi.fn(), destroy: vi.fn() } }))
vi.mock('react', async original => ({ ...await original<typeof import('react')>(),
  useRef: (value: unknown) => ui.slots[ui.cursor++] ??= { current: value },
  useState: (value: unknown) => {
    const slot = ui.cursor++
    if (!(slot in ui.slots)) ui.slots[slot] = value
    return [ui.slots[slot], (next: unknown) => { ui.slots[slot] = typeof next === 'function' ? next(ui.slots[slot]) : next }]
  },
  useCallback: (callback: unknown) => callback,
  useEffect: (effect: () => void | (() => void)) => { ui.effects.push(effect) }
}))
vi.mock('antd', () => ({ App: { useApp: () => ({ notification: ui.notification }) },
  Input: () => null, Radio: { Group: () => null }, Button: () => null }))
vi.mock('react-router', () => ({ useLoaderData: () => ({ instruction: { content: 'base' }, profile: {} }) }))
vi.mock('~/lib/resources', () => ({ useAgentSettings: () => ({ items: null }), loadResourceSnapshot: vi.fn() }))
vi.mock('~/lib/events', () => ({ useOnProjectSettingsChanged: vi.fn() }))
vi.mock('~/lib/i18n', () => ({ useT: () => ({ t: en }) }))
vi.mock('~/components/project/MemoryModelConfig', () => ({ MemoryModelConfig: () => null }))
vi.mock('~/components/common/MsaSwitch', () => ({ MsaSwitch: () => null }))
vi.mock('~/components/common/MsaTextArea', () => ({ MsaTextArea: () => null }))
import Personalization from '~/routes/settings/personalization'
import { MsaTextArea } from '~/components/common/MsaTextArea'
import { api, ApiError } from '~/lib/api'

type Editor = ReactElement<{ value: string; onChange: (event: { target: { value: string } }) => void;
  onBlur: () => Promise<void>; onFocus: () => void }>
function render(): Editor {
  ui.cursor = 0
  ui.effects = []
  const page = Personalization()
  return page.props.children[0].props.children.find((child: ReactElement) => child.type === MsaTextArea)
}
function confirm() {
  const notice = ui.notification.open.mock.lastCall![0] as NotificationArgsProps
  const actions = notice.actions as ReactElement<{ children: ReactElement<ButtonProps>[] }>
  return actions.props.children[1].props.onClick!({} as never)
}
beforeEach(async () => {
  ui.slots = []
  vi.spyOn(api, 'getInstruction').mockResolvedValue({ content: 'base' } as never)
  vi.spyOn(api, 'getProfile').mockResolvedValue({} as never)
  render()
  ui.effects[0]()
  await Promise.resolve()
})

it('dismisses stale confirmation when editing and requires a new decision for the new draft', async () => {
  const put = vi.spyOn(api, 'putInstruction').mockRejectedValue(new ApiError('conflict', 409, 409))
  vi.mocked(api.getInstruction).mockResolvedValue({ content: 'remote' } as never)
  render().props.onChange({ target: { value: 'first' } })
  const first = render().props.onBlur()
  await vi.waitFor(() => expect(ui.notification.open).toHaveBeenCalledOnce())
  render().props.onChange({ target: { value: 'newer' } })
  await first
  expect(put).toHaveBeenCalledOnce()
  expect(render().props.value).toBe('newer')
  const second = render().props.onBlur()
  await vi.waitFor(() => expect(ui.notification.open).toHaveBeenCalledTimes(2))
  put.mockResolvedValue({ content: 'newer' } as never)
  await confirm()
  await second
  expect(put).toHaveBeenLastCalledWith('global', 'newer', 'remote')
})

it('replays a blur after an in-flight overwrite without replacing a newer draft', async () => {
  let finish!: (value: Awaited<ReturnType<typeof api.putInstruction>>) => void
  const put = vi.spyOn(api, 'putInstruction').mockRejectedValueOnce(new ApiError('conflict', 409, 409))
    .mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    .mockResolvedValue({ content: 'base' } as never)
  vi.mocked(api.getInstruction).mockResolvedValue({ content: 'remote' } as never)
  render().props.onChange({ target: { value: 'first' } })
  const pending = render().props.onBlur()
  await vi.waitFor(() => expect(ui.notification.open).toHaveBeenCalledOnce())
  const writing = confirm()
  render().props.onChange({ target: { value: 'base' } })
  await render().props.onBlur()
  expect(put).toHaveBeenCalledTimes(2)
  finish({ content: 'first', scope: 'global', updated_at: '' })
  await writing
  await pending
  await vi.waitFor(() => expect(put).toHaveBeenCalledTimes(3))
  expect(put).toHaveBeenLastCalledWith('global', 'base', 'first', { silent: [409] })
  expect(render().props.value).toBe('base')
})
