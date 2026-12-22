import { expect, it, vi } from 'vitest'
import type { NotificationArgsProps, ButtonProps } from 'antd'
import type { ReactElement } from 'react'
import { ApiError } from '~/lib/api'
import { confirmDocumentOverwrite } from '~/lib/documentConflict'
import en from '~/lib/locales/en.json'

vi.mock('antd', () => ({ Button: () => null }))

function setup() {
  const notification = { open: vi.fn<(config: NotificationArgsProps) => void>(), destroy: vi.fn() }
  const confirmation = { current: null as { destroy: () => void } | null }
  const overwrite = vi.fn<(latest: string) => Promise<void>>().mockResolvedValue()
  const options = { error: new ApiError('conflict', 409, 409), t: en, notification, confirmation,
    isCurrent: () => true, draftUnchanged: () => true,
    fetchLatest: vi.fn().mockResolvedValue({ content: 'latest' }), overwrite }
  const notice = () => notification.open.mock.lastCall![0]
  const confirm = () => {
    const actions = notice().actions as ReactElement<{ children: ReactElement<ButtonProps>[] }>
    return actions.props.children[1].props.onClick!({} as never)
  }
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
