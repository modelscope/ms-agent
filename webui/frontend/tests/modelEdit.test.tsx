import { createElement, type ReactElement, type ReactNode } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it, vi } from 'vitest'
import { ModelEditModal } from '~/components/models/ModelEditModal'
import zh from '~/lib/locales/zh.json'

type ContextField = { children: ReactElement; rules: {
  validator: (rule: unknown, value: string) => Promise<void>
}[] }
const state = vi.hoisted(() => ({ context: undefined as ContextField | undefined }))
vi.mock('~/lib/i18n', () => ({ useT: () => ({ t: zh, lang: 'zh' }) }))
vi.mock('~/components/common/CodeEditor', () => ({ CodeEditor: () => null }))
vi.mock('antd', () => {
  const Form = Object.assign(({ children }: { children: ReactNode }) => children, {
    useForm: () => [{}], useWatch: () => '',
    Item: (props: { name?: string; children: ReactElement }) => {
      if (props.name === 'context_limit') state.context = props as ContextField
      return null
    }
  })
  return { Form, Input: 'input', InputNumber: 'input-number', Select: () => null,
    AutoComplete: () => null, Modal: ({ children }: { children: ReactNode }) => children,
    App: { useApp: () => ({ message: {} }) } }
})

it('keeps raw text and rejects invalid context limits before saving', async () => {
  renderToStaticMarkup(createElement(ModelEditModal, {
    open: true, model: null, defaultProvider: null, providers: [], onClose: vi.fn(), onSaved: vi.fn()
  }))
  const context = state.context!
  expect(context.children.type).toBe('input')
  const validate = (value: string) => context.rules[0].validator({}, value)
  for (const value of ['abc', '1024.5', '1023', '100000001']) await expect(validate(value)).rejects.toThrow('整数')
  for (const value of ['', '1024', '2048', '100000000']) await expect(validate(value)).resolves.toBeUndefined()
})
