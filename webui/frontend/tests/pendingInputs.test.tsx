import { createElement, type ReactNode } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it, vi } from 'vitest'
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

it('shows workspace paths and upload names alongside the queued skill', () => {
  const message: PendingInput['request']['message'] = {
    role: 'user', content: [{ type: 'text', text: 'before' }, { type: 'file', path: 'src/config.json' },
      { type: 'skill', id: 'writer', name: 'Writer' }],
    files: [{ name: 'config.json', path: 'src/config.json', reference: true },
      { name: 'local.txt', path: 'user_files/local.txt' }]
  }
  const input: PendingInput = {
    input_id: 'queued', request: { message }, delivery: 'queue', revision: 1,
    state: 'pending', held: null, dispatching: false
  }
  const html = renderToStaticMarkup(createElement(PendingInputs, {
    sessionId: 'session', inputs: [input], turnId: 'turn', onEdit: vi.fn(), onError: vi.fn()
  }))
  expect(html.match(/@src\/config.json/g)).toHaveLength(1)
  expect(html).toContain('local.txt')
  expect(html).not.toContain('@user_files/local.txt')
  expect(html).toMatch(/before.*@src\/config.json.*\/Writer/)
})
