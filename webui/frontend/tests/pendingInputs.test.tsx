import { readFileSync } from 'node:fs'
import { createElement, type ReactNode } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'
import type { PendingInput } from '~/lib/sessionChat'
import en from '~/lib/locales/en.json'

vi.mock('~/lib/i18n', () => ({ useT: () => ({ t: en }) }))
vi.mock('~/lib/useHydrated', () => ({ useHydrated: () => false }))
vi.mock('antd', () => ({ Button: () => null, Tooltip: ({ children }: { children: ReactNode }) => children }))
vi.mock('@ant-design/icons', () => ({ ArrowUpOutlined: () => null, HolderOutlined: () => null }))
vi.mock('~/assets/icons/edit.svg?react', () => ({ default: () => null }))
vi.mock('~/assets/icons/close.svg?react', () => ({ default: () => null }))
vi.mock('~/components/common/IconButton', () => ({ IconButton: () => null }))
vi.mock('~/components/common/AnimatedHeight', () => ({ AnimatedHeight: ({ children }: { children: ReactNode }) => children }))

import { PendingInputs } from '~/components/chat/PendingInputs'

function render(message: PendingInput['request']['message']) {
  const input: PendingInput = {
    input_id: 'queued', request: { message }, delivery: 'queue', revision: 1,
    state: 'pending', held: null, dispatching: false
  }
  return renderToStaticMarkup(createElement(PendingInputs, {
    sessionId: 'session', inputs: [input], turnId: 'turn', onEdit: vi.fn(), onError: vi.fn()
  }))
}

describe('pending input references', () => {
  it('renders full workspace paths and ordered skill segments as shared inline tags', () => {
    const html = render({ role: 'user', files: [{ name: 'config.json', path: 'src/config.json', reference: true }],
      content: [{ type: 'text', text: 'before' }, { type: 'skill', id: 'writer', name: 'Writer' }, { type: 'text', text: ' after' }] })
    expect(html).toContain('class="msa-inline-reference"><span class="block overflow-clip whitespace-nowrap text-ellipsis">@src/config.json</span>')
    expect(html).toContain('class="msa-inline-reference" title="Writer"><span class="block overflow-clip whitespace-nowrap text-ellipsis">/Writer</span>')
    expect(html).not.toContain('msa-inline-reference truncate')
    expect(html.indexOf('before')).toBeLessThan(html.indexOf('/Writer'))
    expect(html.indexOf('/Writer')).toBeLessThan(html.indexOf(' after'))
    expect(html).not.toContain('[config.json]')
  })
  it('keeps file-only and folder references visible without requiring text', () => {
    const html = render({ role: 'user', content: '', files: [
      { name: 'docs', path: 'workspace/docs', reference: true, type: 'folder' },
      { name: 'a.ts', path: 'workspace/docs/a.ts', reference: true }
    ] })
    expect(html).toContain('@workspace/docs</span>')
    expect(html).toContain('@workspace/docs/a.ts</span>')
    expect(html).toContain('line-clamp-2 whitespace-pre-wrap')
  })
  it('distinguishes external uploads and unmarked files from workspace references', () => {
    const html = render({ role: 'user', content: 'read', files: [
      { name: 'local.txt', path: 'user_files/local.txt', reference: false },
      { name: 'legacy.txt', path: 'docs/legacy.txt' }
    ] })
    expect(html).toContain('class="msa-inline-reference pi-upload"><span class="block overflow-clip whitespace-nowrap text-ellipsis">local.txt</span>')
    expect(html).toContain('class="msa-inline-reference pi-upload"><span class="block overflow-clip whitespace-nowrap text-ellipsis">legacy.txt</span>')
    expect(html).not.toContain('@user_files/local.txt')
    expect(html).not.toContain('@docs/legacy.txt')
    const palette = readFileSync(new URL('../app/components/chat/PendingInputs.css', import.meta.url), 'utf8')
      .match(/\.msa-inline-reference\.pi-upload\s*\{([^}]*)\}/)?.[1]
    expect(palette).toContain('background: var(--msa-fill-tag)')
    expect(palette).toContain('border-color: var(--msa-line-input)')
    expect(palette).toContain('color: var(--msa-text-1)')
  })
  it('retains plain text and escapes filenames rather than parsing arbitrary markup or slash commands', () => {
    expect(render({ role: 'user', content: '/plain text\nsecond line' })).toContain('/plain text\nsecond line')
    const html = render({ role: 'user', content: 'read', files: [
      { name: '<img>.ts', path: 'src/<img>.ts', reference: true }
    ] })
    expect(html).toContain('@src/&lt;img&gt;.ts')
    expect(html).not.toContain('<img>')
  })
})
