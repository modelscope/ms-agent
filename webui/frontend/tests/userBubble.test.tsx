import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { AgentMessage, ChatFileRef } from '~/lib/agentProvider'
import en from '~/lib/locales/en.json'

const state = vi.hoisted(() => ({ missing: new Set<string>(), buttons: [] as { onClick: () => void; disabled?: boolean }[] }))
vi.mock('react/jsx-dev-runtime', async (importOriginal) => {
  const original = await importOriginal<typeof import('react/jsx-dev-runtime')>()
  return { ...original, jsxDEV: (...args: Parameters<typeof original.jsxDEV>) => {
    if (args[0] === 'button') state.buttons.push(args[1] as (typeof state.buttons)[number])
    return original.jsxDEV(...args)
  } }
})
vi.mock('~/lib/i18n', () => ({ useT: () => ({ t: en }) }))
vi.mock('~/lib/workspaceFiles', () => ({ useFileExists: (path: string, exists: boolean) => exists && !state.missing.has(path) }))
vi.mock('~/lib/imageDelivery', () => ({ useImageDelivery: () => new Map() }))
vi.mock('antd', () => ({ Tooltip: ({ children }: { children: React.ReactNode }) => children }))
vi.mock('~/components/common/FileCard', () => ({ FileCard: ({ name, deleted }: { name: string; deleted?: boolean }) =>
  createElement('div', { 'data-upload': name, 'data-deleted': !!deleted }, name) }))

import { UserBubble } from '~/components/messages/UserBubble'
import { historyToAgentMessages } from '~/lib/agentProvider'

const file = (path: string, reference?: boolean, type: ChatFileRef['type'] = 'file'): ChatFileRef => ({
  name: path.split('/').at(-1)!, path, reference, type
})
const render = (message: Partial<AgentMessage>, onOpenFile?: (path: string) => void) =>
  renderToStaticMarkup(createElement(UserBubble, { message: { role: 'user', content: '', ...message }, onOpenFile }))

beforeEach(() => { state.missing.clear(); state.buttons = [] })

describe('user message references', () => {
  it('renders full workspace paths beside skills and text, keeping external uploads as cards', () => {
    const html = render({ files: [file('user_files/upload.txt', false), file('docs/一 二.md', true), file('docs', true, 'folder')],
      segments: [{ type: 'skill', id: 'writer', name: 'Writer' }, { type: 'text', text: 'read\nplease' }] })
    expect(html).toContain('class="flex flex-wrap items-start justify-start gap-2"')
    expect(html).toContain('data-upload="upload.txt"')
    expect(html).not.toContain('data-upload="一 二.md"')
    expect(html).not.toContain('data-upload="docs"')
    expect(html).toContain('@docs/一 二.md')
    expect(html).toContain('@docs')
    expect(html).toContain('class="msa-inline-reference">/Writer</span>')
    expect(html).toContain('read\nplease')
    expect(html).not.toContain('font-mono')
  })
  it('uses the explicit flag, not the upload directory, and leaves unmarked files unchanged', () => {
    const html = render({ files: [file('user_files/picked.txt', true), file('docs/unmarked.txt')] })
    expect(html).toContain('@user_files/picked.txt')
    expect(html).toContain('data-upload="unmarked.txt"')
    expect(html).not.toContain('data-upload="picked.txt"')
  })
  it('opens references in the workspace with a native keyboard-accessible button', () => {
    const open = vi.fn()
    const html = render({ files: [file('docs/readme.md', true)] }, open)
    expect(html).toContain('<button type="button"')
    expect(state.buttons[0].disabled).toBe(false)
    state.buttons[0].onClick()
    expect(open).toHaveBeenCalledExactlyOnceWith('docs/readme.md')
  })
  it.each(['recorded', 'live'])('keeps %s deleted references as disabled tags, not cards', mode => {
    if (mode === 'live') state.missing.add('docs/gone.txt')
    const html = render({ files: [{ ...file('docs/gone.txt', true), exists: mode === 'live' }] }, vi.fn())
    expect(html).toContain('@docs/gone.txt')
    expect(html).toContain('disabled=""')
    expect(html).toContain(en.home.fileDeleted)
    expect(html).not.toContain('data-upload')
    expect(state.buttons[0].disabled).toBe(true)
  })
  it('shows image delivery status without turning workspace media into upload previews', () => {
    const html = render({ files: [{ ...file('images/pic.png', true, 'image'), delivery: 'degraded' }] })
    expect(html).toContain('@images/pic.png')
    expect(html).toContain(en.chat.imageNotSent)
    expect(html).not.toContain('data-upload')
    expect(html).not.toContain('<img')
  })
  it('preserves reference presentation through history conversion', () => {
    const messages = historyToAgentMessages([{ role: 'user', content: 'read', files: [file('docs/a.txt', true), file('user_files/b.txt', false)],
      segments: [{ type: 'skill', id: 'reader', name: 'Reader' }, { type: 'text', text: 'read' }] }])
    const html = render(messages[0])
    expect(html).toContain('@docs/a.txt')
    expect(html).toContain('/Reader')
    expect(html).toContain('data-upload="b.txt"')
  })
  it('retains text-only messages and escapes reference paths as text', () => {
    expect(render({ content: 'first\nsecond' })).toContain('first\nsecond')
    const html = render({ files: [file('docs/<img onerror=alert(1)>.md', true)] })
    expect(html).toContain('@docs/&lt;img onerror=alert(1)&gt;.md')
    expect(html).not.toContain('<img')
  })
})
