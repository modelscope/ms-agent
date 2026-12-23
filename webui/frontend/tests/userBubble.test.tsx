import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it, vi } from 'vitest'
import en from '~/lib/locales/en.json'
import { UserBubble } from '~/components/messages/UserBubble'
import { historyToAgentMessages } from '~/lib/agentProvider'

vi.mock('~/lib/i18n', () => ({ useT: () => ({ t: en }) }))
vi.mock('~/lib/workspaceFiles', () => ({ useFileExists: (_path: string, exists: boolean) => exists }))
vi.mock('~/lib/imageDelivery', () => ({ useImageDelivery: () => new Map() }))
vi.mock('antd', () => ({ Tooltip: ({ children }: { children: React.ReactNode }) => children }))
vi.mock('~/components/common/FileCard', () => ({ FileCard: () => null }))

it('replays inline references exactly once in text order', () => {
  const [message] = historyToAgentMessages([{ role: 'user', content: 'read note', files: [
    { name: 'note', path: 'docs/note', reference: true, exists: true }
  ], segments: [{ type: 'text', text: 'read ' }, { type: 'file', path: 'docs/note' },
    { type: 'text', text: ' first' }] }])
  const html = renderToStaticMarkup(createElement(UserBubble, { message, onOpenFile: vi.fn() }))
  expect(html.match(/@docs\/note/g)).toHaveLength(1)
  expect(html).toMatch(/read .*@docs\/note.* first/)
})

it('replays explicit references as paths and disables unavailable ones', () => {
  const [message] = historyToAgentMessages([{ role: 'user', content: 'read', files: [
    { name: 'picked.txt', path: 'user_files/picked.txt', reference: true, exists: true },
    { name: 'gone.txt', path: 'docs/gone.txt', reference: true, exists: false },
    { name: 'legacy.txt', path: 'docs/legacy.txt' }
  ] }])
  const html = renderToStaticMarkup(createElement(UserBubble, { message, onOpenFile: vi.fn() }))
  expect(html).toContain('@user_files/picked.txt')
  expect(html).not.toContain('@docs/legacy.txt')
  expect(html).toContain('@docs/gone.txt')
  expect(html).toContain('disabled=""')
  expect(html).toContain(en.home.fileUnavailable)
  expect(html).not.toContain(en.home.fileDeleted)
})
