import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { NotificationArgsProps, ButtonProps } from 'antd'
import type { ReactElement } from 'react'
import { api, ApiError } from '~/lib/api'
import { confirmDocumentOverwrite } from '~/lib/documentConflict'
import Personalization from '~/routes/settings/personalization'
import { MsaTextArea } from '~/components/common/MsaTextArea'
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

function confirmNotice(notice: NotificationArgsProps) {
  const actions = notice.actions as ReactElement<{ children: ReactElement<ButtonProps>[] }>
  return actions.props.children[1].props.onClick!({} as never)
}

function setup() {
  const notification = { open: vi.fn<(config: NotificationArgsProps) => void>(), destroy: vi.fn() }
  const confirmation = { current: null as { destroy: () => void } | null }
  const overwrite = vi.fn<(latest: string) => Promise<void>>().mockResolvedValue()
  const options = { error: new ApiError('conflict', 409, 409), t: en, notification, confirmation,
    isCurrent: () => true, draftUnchanged: () => true,
    fetchLatest: vi.fn().mockResolvedValue({ content: 'latest' }), overwrite }
  const notice = () => notification.open.mock.lastCall![0]
  const confirm = () => confirmNotice(notice())
  return { options, notification, confirmation, overwrite, notice, confirm }
}

it('uses a persistent, nonmodal prompt and dismisses without writing', async () => {
  const test = setup()
  const pending = confirmDocumentOverwrite(test.options)
  await vi.waitFor(() => expect(test.notification.open).toHaveBeenCalledOnce())
  expect(test.notice()).toMatchObject({ duration: 0, role: 'alert', title: en.widgets.documentConflictTitle })
  test.confirmation.current!.destroy()
  await pending
  expect(test.confirmation.current).toBeNull()
  expect(test.overwrite).not.toHaveBeenCalled()
})

it('keeps the write pending after dismissal, ignores duplicate confirmation and sends the latest baseline', async () => {
  const test = setup()
  let finish!: () => void
  test.overwrite.mockReturnValue(new Promise<void>(resolve => { finish = resolve }))
  const settled = vi.fn()
  const pending = confirmDocumentOverwrite(test.options).then(settled)
  await vi.waitFor(() => expect(test.notification.open).toHaveBeenCalledOnce())
  const click = test.confirm
  const writing = click()
  click()
  expect(test.overwrite).toHaveBeenCalledExactlyOnceWith('latest')
  test.confirmation.current!.destroy()
  await Promise.resolve()
  expect(settled).not.toHaveBeenCalled()
  finish()
  await writing
  await pending
  expect(settled).toHaveBeenCalledOnce()
})

it.each(['draft', 'scope'] as const)('does not overwrite after the %s changes during confirmation', async kind => {
  const test = setup()
  let current = true
  if (kind === 'draft') test.options.draftUnchanged = () => current
  else test.options.isCurrent = () => current
  const pending = confirmDocumentOverwrite(test.options)
  await vi.waitFor(() => expect(test.notification.open).toHaveBeenCalledOnce())
  current = false
  await test.confirm()
  await pending
  expect(test.overwrite).not.toHaveBeenCalled()
  expect(test.confirmation.current).toBeNull()
})

it('retains the draft on a second conflict without automatically retrying', async () => {
  const test = setup()
  test.overwrite.mockRejectedValue(new ApiError('changed again', 409, 409))
  const pending = confirmDocumentOverwrite(test.options)
  await vi.waitFor(() => expect(test.notification.open).toHaveBeenCalledOnce())
  await test.confirm()
  await pending
  expect(test.overwrite).toHaveBeenCalledOnce()
  expect(test.confirmation.current).toBeNull()
})

it('does not show a late prompt after leaving the editor', async () => {
  const test = setup()
  let finish!: (value: { content: string }) => void
  test.options.fetchLatest.mockReturnValue(new Promise(resolve => { finish = resolve }))
  let current = true
  test.options.isCurrent = () => current
  const pending = confirmDocumentOverwrite(test.options)
  current = false
  finish({ content: 'latest' })
  await pending
  expect(test.notification.open).not.toHaveBeenCalled()
  expect(test.overwrite).not.toHaveBeenCalled()
})

describe('personalization instruction conflicts', () => {
  type Editor = ReactElement<{ value: string; onChange: (event: { target: { value: string } }) => void;
    onBlur: () => Promise<void>; onFocus: () => void }>
  function render(): Editor {
    ui.cursor = 0
    ui.effects = []
    return Personalization().props.children[0].props.children.find(
      (child: ReactElement) => child.type === MsaTextArea)
  }
  const confirm = () => confirmNotice(ui.notification.open.mock.lastCall![0])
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
})
